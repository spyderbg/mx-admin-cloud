"""Issue #104 (B1 policy, B2 durability): the shared subscription availability record — observations and their
generations, the single probe and its lifecycle, the operator's clear, crash recovery at every persistence boundary,
bounded history without resurrection, the strict reader (fail closed), rebuild, the operator commands, and two
processes racing for the probe.

Deterministic: explicit clocks; real processes (and their tags) only where a probe's liveness is the subject. No model,
no CLI login, no component integration (Issue #104 B3/B4).
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import pytest

from feature_coordinator.cli import main as cli_main
from feature_coordinator.errors import StateDirError
from feature_coordinator.issue_sync import SimulatedCrash
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.store import StateStore, atomic_write_json
from feature_coordinator.subscription_availability import (
    ALLOW, AVAILABLE, COOLING, DEFER, HISTORY_KEEP, PROBE, PROBE_DUE, PROBING, SETTLED_KEEP,
    SHARED_HORIZON_SECONDS, AvailabilityRecord, admission, new_scope, observation, observation_id, view,
)
from feature_coordinator import subscription_availability
from feature_coordinator.subscription_ledger import (
    admit, clear, complete_clears, held, load, observe, pending_clears, probe_status, rebuild, rebuild_record,
    reconcile, recover_probes, release, release_holder, start_probe,
)
from feature_coordinator.subscription_limit import SubscriptionLimit
from feature_coordinator.subscription_scope import directory

T0 = 1_796_200_000.0
SCOPE, OTHER = "cc1-" + "a" * 24, "cc1-" + "b" * 24
NOTICE = "You've hit your 5-hour limit · resets 3:50pm (Europe/Sofia)"
TAG = "FC_REVIEW_RUN"
ROOT = Path(__file__).resolve().parents[2]


def limit(reset: float | None = None, kind: str = "five_hour") -> SubscriptionLimit:
    return SubscriptionLimit(NOTICE, kind, reset, "cli-epoch" if reset is not None else "", ("result.api_error",))


def obs(name: Any, at: float, *, reset: float | None = None, component: str = "review",
        interval: float = 900) -> dict[str, Any]:
    return observation(limit(reset), at, interval_seconds=interval, obs_id=observation_id(component, "f", name),
                       component=component, subject=f"subject {name}", recorded_by="test")


def kinds(store: StateStore, prefix: str = "subscription-") -> list[str]:
    """The events of *prefix*, without the key's one-time `subscription-initialized` (its own tests:
    test_fc_subscription_review_fixes)."""
    return [e["kind"] for e in store.events()
            if e["kind"].startswith(prefix) and e["kind"] != "subscription-initialized"]


def scope_of(store: StateStore, scope: str = SCOPE) -> dict[str, Any]:
    return load(store).scopes[scope]


def revision(store: StateStore) -> int:
    return (store.load_record("subscription", "availability") or {}).get("revision", 0)


def cooled(store: StateStore, at: float = T0, **kwargs: Any) -> dict[str, Any]:
    """One recorded observation at *at* (no reliable reset: until at + 900)."""
    entry = obs("first", at, **kwargs)
    assert observe(store, SCOPE, entry, now=at) == "recorded"
    return entry


@pytest.fixture
def sleeper() -> Iterator[Any]:
    """Start real processes (optionally tagged); all are killed afterwards."""
    started: list[subprocess.Popen[bytes]] = []

    def start(tag: str = "") -> tuple[subprocess.Popen[bytes], dict[str, Any]]:
        env = {**os.environ, **({TAG: tag} if tag else {})}
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=env)  # pylint: disable=consider-using-with
        started.append(proc)
        identity = ProcessIdentity.of_pid(proc.pid)
        assert identity is not None
        return proc, identity.to_dict()
    yield start
    for proc in started:
        proc.kill()
        proc.wait()


def dead_identity(sleeper: Any) -> dict[str, Any]:
    proc, identity = sleeper()
    proc.kill()
    proc.wait()
    return identity


# -- 1. the pure policy --------------------------------------------------------------------------------------------

def test_a_reliable_reset_plus_margin_else_the_recheck_interval() -> None:
    reliable = obs(1, T0, reset=T0 + 3 * 3600)
    assert (reliable["until_epoch"], reliable["reliable"], reliable["reset_source"]) == (T0 + 3 * 3600 + 60, True,
                                                                                         "cli-epoch")
    fallback = obs(2, T0)
    assert (fallback["until_epoch"], fallback["reliable"], fallback["reset_at"]) == (T0 + 900, False, None)
    beyond = obs(3, T0, reset=T0 + SHARED_HORIZON_SECONDS + 1)  # not believed: the fallback applies
    assert (beyond["until_epoch"], beyond["reliable"], beyond["reset_source"]) == (T0 + 900, False, "")
    assert obs(4, T0, reset=T0 + SHARED_HORIZON_SECONDS)["until_epoch"] == T0 + SHARED_HORIZON_SECONDS + 60
    assert obs(5, T0, reset=T0 - 10)["until_epoch"] == T0 + 900          # a reset already past: fallback
    assert obs(6, T0, interval=5)["until_epoch"] == T0 + 60              # never more often than every 60 s
    with pytest.raises(ValueError):
        observation_id("integration-review", "x")                       # M4 is not covered (Issue #104)


def test_states_and_admission_from_the_record_and_the_clock_alone() -> None:
    assert admission(None, "task:t:L1", T0).verdict == ALLOW and view(None, T0).state == AVAILABLE
    scope = new_scope()
    scope["observations"].append({**obs(1, T0), "generation": 1})
    scope["generation"] = 1
    assert (view(scope, T0 + 899).state, admission(scope, "task:t:L1", T0 + 899).until) == (COOLING, T0 + 900)
    assert admission(scope, "task:t:L1", T0 + 899).verdict == DEFER
    assert (view(scope, T0 + 900).state, admission(scope, "task:t:L1", T0 + 900).verdict) == (PROBE_DUE, PROBE)
    assert "reported by review subject 1" in admission(scope, "task:t:L1", T0).reason


def test_overlapping_observations_take_the_latest_end_and_never_shorten(store: StateStore) -> None:
    observe(store, SCOPE, obs("long", T0, reset=T0 + 7200), now=T0)
    observe(store, SCOPE, obs("short", T0 + 60, component="task"), now=T0 + 60)  # ends at T0 + 960: earlier
    seen = view(scope_of(store), T0 + 1000)
    assert (seen.state, seen.until, seen.source["id"]) == (COOLING, T0 + 7260, "review:f:long")
    observe(store, SCOPE, obs("longer", T0 + 120, reset=T0 + 9000, component="planning"), now=T0 + 120)
    assert view(scope_of(store), T0 + 7300).until == T0 + 9060


# -- 2. durable observations ---------------------------------------------------------------------------------------

def test_an_observation_is_recorded_once_with_a_new_generation(store: StateStore) -> None:
    entry = cooled(store)
    assert scope_of(store)["observations"][0]["generation"] == 1 and kinds(store) == ["subscription-observed"]
    before = revision(store)
    assert observe(store, SCOPE, entry, now=T0 + 5) == "duplicate"   # the settlement re-observes: nothing changes
    assert revision(store) == before and kinds(store) == ["subscription-observed"]
    assert observe(store, SCOPE, obs("second", T0 + 10), now=T0 + 10) == "recorded"
    assert [o["generation"] for o in scope_of(store)["observations"]] == [1, 2] and scope_of(store)["generation"] == 2


def test_scopes_are_isolated(store: StateStore) -> None:
    cooled(store)
    assert held(store, SCOPE, "task:t:L1", now=T0 + 1).verdict == DEFER
    assert held(store, OTHER, "task:t:L1", now=T0 + 1).verdict == ALLOW   # another account: unaffected


def test_deferral_and_reading_write_nothing(store: StateStore) -> None:
    assert held(store, SCOPE, now=T0).verdict == ALLOW and not directory(store.root).exists()
    assert admit(store, SCOPE, "task:t:L1", component="task", subject="t", now=T0).verdict == ALLOW
    assert not directory(store.root).exists()                        # allowed: nothing written
    cooled(store)
    before, events = revision(store), len(store.events())
    for when in (T0 + 1, T0 + 500, T0 + 899):
        assert admit(store, SCOPE, "task:t:L1", component="task", subject="t", now=when).verdict == DEFER
    assert (revision(store), len(store.events())) == (before, events)   # a deferral never extends anything
    assert view(scope_of(store), T0 + 900).state == PROBE_DUE


def test_invalid_arguments_are_refused(store: StateStore) -> None:
    with pytest.raises(ValueError):
        observe(store, "not-a-scope", obs(1, T0), now=T0)
    with pytest.raises(ValueError):
        observe(store, SCOPE, {**obs(1, T0), "until_epoch": T0}, now=T0)
    with pytest.raises(ValueError):
        admit(store, SCOPE, "review:x", component="task", subject="t", now=T0)   # holder of another component
    with pytest.raises(ValueError):
        admit(store, SCOPE, "task:t:L1", component="task", subject="t", now=T0, tags=[["bad name", "x"]])
    with pytest.raises(ValueError):
        release(store, SCOPE, "task:t:L1", "limit", now=T0)              # a limit is observed, never released


# -- 3. the single probe ---------------------------------------------------------------------------------------------

def test_exactly_one_probe_and_no_lease_time(store: StateStore) -> None:
    cooled(store)
    granted = admit(store, SCOPE, "task:t:L4", component="task", subject="t launch 4", now=T0 + 900, tags=[[TAG,
                                                                                                         "tag-1234"]])
    assert (granted.verdict, granted.generation) == (PROBE, 1)
    probe = scope_of(store)["probe"]
    assert (probe["holder"], probe["generation"], probe["granted_epoch"], probe["tags"]) == (
        "task:t:L4", 1, T0 + 900, [[TAG, "tag-1234"]])
    assert probe["reserver"] == ProcessIdentity.current().to_dict()
    for when in (T0 + 901, T0 + 900 + 600, T0 + 30 * 86400):          # never a second probe while it is held
        other = admit(store, SCOPE, "review:f:pr1-g1:review-x", component="review", subject="r", now=when)
        assert (other.verdict, other.state) == (DEFER, PROBING) and "no second probe" in other.reason
    before = revision(store)
    assert admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 950).verdict == PROBE
    assert revision(store) == before                                   # the holder again: idempotent
    assert kinds(store).count("subscription-probe-reserved") == 1


def test_the_probe_start_is_recorded_before_the_cli_starts(store: StateStore) -> None:
    cooled(store)
    assert not start_probe(store, SCOPE, "task:t:L4", now=T0 + 900)   # no reservation: it must not start
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    assert not start_probe(store, SCOPE, "task:t:L9", now=T0 + 901)   # not the holder
    assert start_probe(store, SCOPE, "task:t:L4", now=T0 + 901, tags=[["FC_RUN_TAG", "run-abcd"]])
    started = scope_of(store)["probe"]["started"]
    assert started["process"] == ProcessIdentity.current().to_dict() and started["tags"] == [["FC_RUN_TAG",
                                                                                               "run-abcd"]]
    assert start_probe(store, SCOPE, "task:t:L4", now=T0 + 902)       # the same process again: idempotent
    other = {"pid": 1, "start_ticks": 1, "boot_id": "x"}
    assert not start_probe(store, SCOPE, "task:t:L4", now=T0 + 903, process=other)  # started by another process


def test_a_new_limit_while_the_probe_is_reserved_stops_it_from_starting(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    observe(store, SCOPE, obs("review-meanwhile", T0 + 905), now=T0 + 905)
    assert view(scope_of(store), T0 + 906).state == COOLING
    assert not start_probe(store, SCOPE, "task:t:L4", now=T0 + 906)
    assert admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 906).verdict == DEFER


def test_a_success_resolves_only_the_generation_it_was_authorized_against(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    observe(store, SCOPE, obs("newer", T0 + 950, reset=T0 + 5000), now=T0 + 950)   # generation 2, after the grant
    assert release(store, SCOPE, "task:t:L4", "success", now=T0 + 1000) == "resolved"
    scope = scope_of(store)
    assert (scope["resolved"]["generation"], scope["resolved"]["before_epoch"], scope["floor_epoch"]) == (
        1, T0 + 900, T0 + 900)
    assert view(scope, T0 + 1000).state == COOLING                     # the newer limit is not cleared
    assert view(scope, T0 + 5060).state == PROBE_DUE                   # and still needs its own probe


def test_a_successful_probe_ends_the_cooldown(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "planning:issue-7:e42:run-1", component="planning", subject="#7", now=T0 + 900)
    assert release(store, SCOPE, "planning:issue-7:e42:run-1", "success", now=T0 + 960) == "resolved"
    assert view(scope_of(store), T0 + 960).state == AVAILABLE and scope_of(store)["cleared"] is None
    assert held(store, SCOPE, "task:t:L1", now=T0 + 961).verdict == ALLOW
    assert kinds(store)[-1] == "subscription-recovered"


def test_only_the_current_holder_recovers_and_nothing_else_is_a_recovery(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    before = revision(store)
    assert release(store, SCOPE, "task:t:L9", "success", now=T0 + 910) == "unknown"   # an unknown holder
    assert release(store, OTHER, "task:t:L4", "success", now=T0 + 910) == "unknown"   # another scope
    assert revision(store) == before and view(scope_of(store), T0 + 910).state == PROBING
    for why in ("cancelled", "timeout", "malformed output", "an unrelated failure"):
        assert release(store, SCOPE, "task:t:L4", "inconclusive", now=T0 + 920, reason=why) == "released"
        assert view(scope_of(store), T0 + 920).state == PROBE_DUE      # never AVAILABLE
        assert scope_of(store)["resolved"] is None
        admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 920)  # the next probe
    assert release(store, SCOPE, "task:t:L4", "inconclusive", now=T0 + 930) == "released"
    assert release(store, SCOPE, "task:t:L4", "inconclusive", now=T0 + 931) == "unknown"  # already released


def test_the_holders_own_limit_ends_its_probe_with_a_new_cooldown(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    assert observe(store, SCOPE, obs("probe-limit", T0 + 920, component="task"), now=T0 + 920,
                   holder="task:t:L4") == "recorded"
    scope = scope_of(store)
    assert scope["probe"] is None and view(scope, T0 + 921).until == T0 + 920 + 900
    assert scope["history"][-1]["outcome"] == "limit"


def test_an_observation_older_than_a_successful_probe_never_comes_back(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    release(store, SCOPE, "task:t:L4", "success", now=T0 + 1000)
    late = obs("collected-late", T0 + 899, reset=T0 + 9999)   # a reviewer's result collected after the success
    assert observe(store, SCOPE, late, now=T0 + 1100) == "superseded"
    assert observe(store, SCOPE, obs("at-the-grant", T0 + 900), now=T0 + 1100) == "superseded"
    assert view(scope_of(store), T0 + 1100).state == AVAILABLE
    assert observe(store, SCOPE, obs("after-the-grant", T0 + 901), now=T0 + 1100) == "recorded"  # a newer limit


# -- 4. probe recovery: process identity, tags, the component's settlement -------------------------------------------

def test_a_live_reserving_process_keeps_the_probe(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    _proc, identity = sleeper()
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900, process=identity)
    rows = recover_probes(store, now=T0 + 99999)
    assert rows[0]["status"] == "active" and scope_of(store)["probe"] is not None


def test_an_abandoned_probe_is_released_never_as_a_success(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900, process=dead_identity(sleeper),
          tags=[[TAG, "gone-tag-1"]])
    rows = recover_probes(store, now=T0 + 1000)
    assert rows[0]["status"] == "abandoned"
    scope = scope_of(store)
    assert scope["probe"] is None and scope["resolved"] is None and view(scope, T0 + 1000).state == PROBE_DUE
    assert scope["history"][-1]["kind"] == "abandoned" and kinds(store)[-1] == "subscription-probe-abandoned"
    assert not recover_probes(store, now=T0 + 1001)


def test_a_process_carrying_its_tag_keeps_the_probe(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    sleeper("live-tag-5678")
    admit(store, SCOPE, "review:f:e:review-1", component="review", subject="r", now=T0 + 900,
          process=dead_identity(sleeper), tags=[[TAG, "live-tag-5678"]])
    assert recover_probes(store, now=T0 + 1000)[0]["status"] == "active"
    # a started probe: its CLI's tag recorded at the start keeps it, whatever the reserver
    cooled_scope = scope_of(store)
    assert cooled_scope["probe"] is not None


def test_a_started_probe_lives_with_its_process(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900, process=dead_identity(sleeper))
    proc, identity = sleeper()
    assert start_probe(store, SCOPE, "task:t:L4", now=T0 + 901, process=identity)
    assert recover_probes(store, now=T0 + 1000)[0]["status"] == "active"
    proc.kill()
    proc.wait()
    assert recover_probes(store, now=T0 + 1001)[0]["status"] == "abandoned"
    assert scope_of(store)["probe"] is None


def test_unknown_ownership_fails_closed(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    rows = recover_probes(store, now=T0 + 1000, alive=lambda _identity: None)
    assert rows[0]["status"] == "unknown" and scope_of(store)["probe"] is not None
    assert held(store, SCOPE, "task:t:L5", now=T0 + 1000).verdict == DEFER


def test_the_components_settlement_releases_a_probe_whose_owner_lives_on(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    sleeper("still-running-1")
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900, tags=[[TAG, "still-running-1"]])
    assert probe_status(scope_of(store)["probe"], settled=lambda _p: True)[0] == "active"   # processes win
    admit_scope = scope_of(store)
    admit_scope["probe"]["tags"] = []
    assert probe_status(admit_scope["probe"])[0] == "active"            # this (reserving) process lives
    assert probe_status(admit_scope["probe"], settled=lambda _p: True)[0] == "abandoned"
    assert probe_status(admit_scope["probe"], settled=lambda _p: None)[0] == "active"


def test_a_settled_launch_cannot_release_a_probe_whose_process_lives(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900, process=dead_identity(sleeper))
    _proc, identity = sleeper()
    start_probe(store, SCOPE, "task:t:L4", now=T0 + 901, process=identity)
    probe = scope_of(store)["probe"]
    assert probe_status(probe, settled=lambda _p: True)[0] == "active"  # the probe process lives: never released
    assert recover_probes(store, now=T0 + 902, settled=lambda _p: True)[0]["status"] == "active"
    assert scope_of(store)["probe"] is not None


def test_a_probe_its_component_has_not_judged_yet_stays_reserved(store: StateStore, sleeper: Any) -> None:
    cooled(store)                                                       # B4: e.g. a reviewer's uncollected result
    gone = dead_identity(sleeper)
    admit(store, SCOPE, "review:review-0001", component="review", subject="r", now=T0 + 900, process=gone)
    start_probe(store, SCOPE, "review:review-0001", now=T0 + 901, process=gone)
    probe = scope_of(store)["probe"]
    assert probe_status(probe, settled=lambda _p: False)[0] == "active"  # every process gone, the outcome unjudged
    assert probe_status(probe, settled=lambda _p: None)[0] == "abandoned"
    assert recover_probes(store, now=T0 + 902, settled=lambda _p: False)[0]["status"] == "active"
    assert recover_probes(store, now=T0 + 903, settled=lambda _p: True)[0]["status"] == "abandoned"
    assert scope_of(store)["probe"] is None


def test_release_holder_releases_only_that_holder_and_never_as_a_success(store: StateStore) -> None:
    cooled(store)
    observe(store, OTHER, obs("other", T0), now=T0)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    admit(store, OTHER, "task:t:L4", component="task", subject="t", now=T0 + 900)
    assert release_holder(store, "task:t:L4", now=T0 + 910, reason="runs elsewhere", except_scope=SCOPE) == [OTHER]
    assert scope_of(store)["probe"]["holder"] == "task:t:L4" and scope_of(store, OTHER)["probe"] is None
    assert scope_of(store, OTHER)["resolved"] is None
    assert release_holder(store, "task:t:L5", now=T0 + 911, reason="x") == []


def test_pruning_keeps_the_unresolved_state_and_the_probe(store: StateStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subscription_availability, "EXPIRED_KEEP", 3)
    for i in range(12):
        observe(store, SCOPE, obs(i, T0 + i * 1000), now=T0 + i * 1000)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 20000)
    observe(store, OTHER, obs("prune-trigger", T0 + 20001), now=T0 + 20001)
    for i in range(12, 20):                                            # more pruning while the probe is reserved
        observe(store, SCOPE, obs(i, T0 + 20000 + i), now=T0 + 20000 + i)
    scope = scope_of(store)
    assert scope["probe"]["holder"] == "task:t:L4" and scope["probe"]["generation"] == 12
    assert view(scope, T0 + 30000).state == PROBING and scope["generation"] == 20
    assert release(store, SCOPE, "task:t:L4", "success", now=T0 + 30001) == "resolved"
    assert view(scope_of(store), T0 + 30001).state == PROBE_DUE           # the newer observations (13..20) stay


# -- 5. the operator's clear ---------------------------------------------------------------------------------------

def test_an_explicit_clear_is_previewed_then_settles_everything_recorded(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    observe(store, SCOPE, obs("again", T0 + 910), now=T0 + 910)
    preview = clear(store, SCOPE, actor="operator", reason="plan upgraded", now=T0 + 920)
    assert (preview["applied"], preview["state"], preview["probe"]) == (False, COOLING, "task:t:L4")
    assert view(scope_of(store), T0 + 920).state == COOLING
    done = clear(store, SCOPE, actor="operator", reason="plan upgraded", now=T0 + 920, apply=True, request="r1")
    scope = scope_of(store)
    assert done["applied"] and view(scope, T0 + 920).state == AVAILABLE and scope["probe"] is None
    assert (scope["cleared"]["generation"], scope["cleared"]["reason"], scope["resolved"]) == (2, "plan upgraded", None)
    assert release(store, SCOPE, "task:t:L4", "success", now=T0 + 930) == "unknown"   # the dropped probe
    assert observe(store, SCOPE, obs("before-the-clear", T0 + 915), now=T0 + 930) == "superseded"
    assert observe(store, SCOPE, obs("at-the-clear", T0 + 920), now=T0 + 930) == "superseded"
    assert observe(store, SCOPE, obs("after-the-clear", T0 + 925), now=T0 + 930) == "recorded"
    assert clear(store, SCOPE, actor="operator", reason="x", now=T0 + 940, apply=True, request="r1")["repeated"]
    assert kinds(store).count("subscription-clear-requested") == 1 and kinds(store).count("subscription-cleared") == 1


def test_a_clear_needs_a_reason_and_a_known_scope(store: StateStore) -> None:
    cooled(store)
    with pytest.raises(ValueError):
        clear(store, SCOPE, actor="operator", reason=" ", now=T0, apply=True)
    assert clear(store, OTHER, actor="operator", reason="x", now=T0, apply=True)["problem"]


# -- 6. crash recovery at every persistence boundary -------------------------------------------------------------------

def test_crash_before_the_observation_is_written_is_recovered_from_component_evidence(store: StateStore) -> None:
    evidence = obs("from-the-component-record", T0, component="task")   # e.g. the task's evidence event
    assert held(store, SCOPE, now=T0 + 1).verdict == ALLOW               # nothing was written yet
    assert reconcile(store, [(SCOPE, evidence)], now=T0 + 2)["recorded"] == 1
    assert held(store, SCOPE, now=T0 + 3).verdict == DEFER
    assert reconcile(store, [(SCOPE, evidence)], now=T0 + 4) == {"recorded": 0, "duplicate": 1, "superseded": 0,
                                                                   "folded": 0}


def test_crash_after_the_observation_before_the_component_settles(store: StateStore) -> None:
    entry = obs("first", T0)
    with pytest.raises(SimulatedCrash):
        observe(store, SCOPE, entry, now=T0, faults={"crash-after-subscription-observed"})
    assert held(store, SCOPE, now=T0 + 1).verdict == DEFER               # the cooldown is in force
    assert scope_of(store)["history"][-1]["kind"] == "observed" and kinds(store) == []  # the mirror line is lost only
    assert observe(store, SCOPE, entry, now=T0 + 60) == "duplicate"      # the component's settlement, later
    assert kinds(store) == [] and len(scope_of(store)["observations"]) == 1


def test_crash_during_the_probe_reservation(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    reserver = dead_identity(sleeper)   # the reserving process dies right after the write
    with pytest.raises(SimulatedCrash):
        admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900, process=reserver,
              tags=[[TAG, "never-started"]], faults={"crash-after-probe-reserved"})
    assert held(store, SCOPE, "review:x:y:z", now=T0 + 901).verdict == DEFER   # reserved: nobody else probes
    assert recover_probes(store, now=T0 + 902)[0]["status"] == "abandoned"
    assert view(scope_of(store), T0 + 902).state == PROBE_DUE           # never a recovery


def test_crash_during_the_probe_process_startup(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900, process=dead_identity(sleeper))
    starter = dead_identity(sleeper)
    with pytest.raises(SimulatedCrash):
        start_probe(store, SCOPE, "task:t:L4", now=T0 + 901, process=starter, faults={"crash-after-probe-started"})
    assert scope_of(store)["probe"]["started"]["process"] == starter
    assert recover_probes(store, now=T0 + 902)[0]["status"] == "abandoned"


def test_crash_after_a_successful_recovery_before_local_completion(store: StateStore) -> None:
    cooled(store)
    admit(store, SCOPE, "review:f:e:review-1", component="review", subject="r", now=T0 + 900)
    with pytest.raises(SimulatedCrash):
        release(store, SCOPE, "review:f:e:review-1", "success", now=T0 + 950, faults={"crash-after-probe-released"})
    assert view(scope_of(store), T0 + 951).state == AVAILABLE           # durable before the component completes
    before = revision(store)
    assert release(store, SCOPE, "review:f:e:review-1", "success", now=T0 + 990) == "resolved"   # its retry
    assert revision(store) == before


def test_crash_during_an_operator_clear(store: StateStore) -> None:
    """A recorded intent IS the operator's decision: the live record (completed later) and a rebuild apply it alike."""
    cooled(store)
    with pytest.raises(SimulatedCrash):
        clear(store, SCOPE, actor="operator", reason="upgrade", now=T0 + 10, apply=True, request="r1",
              faults={"crash-after-clear-intent"})
    assert view(scope_of(store), T0 + 11).state == COOLING and kinds(store)[-1] == "subscription-clear-requested"
    assert [i["request"] for i in pending_clears(store, load(store))] == ["r1"]
    rebuilt = rebuild_record(store.events(), [], now=T0 + 12)
    assert rebuilt.scopes[SCOPE]["cleared"]["request"] == "r1" and not subscription_availability.counted(
        rebuilt.scopes[SCOPE])
    assert complete_clears(store, now=T0 + 12) == ["r1"] and complete_clears(store, now=T0 + 13) == []
    scope = scope_of(store)
    assert (scope["cleared"]["generation"], scope["cleared"]["before_epoch"]) == (1, T0 + 10)  # as recorded, not now
    assert view(scope, T0 + 13).state == AVAILABLE and pending_clears(store, load(store)) == []
    observe(store, SCOPE, obs("new", T0 + 30), now=T0 + 30)
    with pytest.raises(SimulatedCrash):
        clear(store, SCOPE, actor="operator", reason="again", now=T0 + 40, apply=True, request="r2",
              faults={"crash-after-subscription-cleared"})
    assert scope_of(store)["cleared"]["request"] == "r2" and view(scope_of(store), T0 + 41).state == AVAILABLE
    assert complete_clears(store, now=T0 + 42) == []                    # committed already: nothing to replay


def test_a_replayed_clear_never_removes_newer_observations_or_probes(store: StateStore) -> None:
    cooled(store)                                                       # generation 1
    with pytest.raises(SimulatedCrash):
        clear(store, SCOPE, actor="operator", reason="upgrade", now=T0 + 100, apply=True, request="r1",
              faults={"crash-after-clear-intent"})
    observe(store, SCOPE, obs("after-the-intent", T0 + 200), now=T0 + 200)  # generation 2, after the operator's look
    complete_clears(store, now=T0 + 300)
    scope = scope_of(store)
    assert scope["cleared"]["generation"] == 1 and view(scope, T0 + 300).state == COOLING
    assert [o["id"] for o in subscription_availability.counted(scope)] == ["review:f:after-the-intent"]
    # a probe granted after a pending intent survives its replay; one granted before it does not
    cooled_again = obs("third", T0 + 2000)
    observe(store, SCOPE, cooled_again, now=T0 + 2000)
    with pytest.raises(SimulatedCrash):
        clear(store, SCOPE, actor="operator", reason="x", now=T0 + 3000, apply=True, request="r2",
              faults={"crash-after-clear-intent"})
    observe(store, SCOPE, obs("fourth", T0 + 3001), now=T0 + 3001)
    admit(store, SCOPE, "task:t:L9", component="task", subject="t", now=T0 + 3901)  # granted after the intent
    complete_clears(store, now=T0 + 3902)
    assert scope_of(store)["probe"]["holder"] == "task:t:L9"
    assert [o["id"] for o in subscription_availability.counted(scope_of(store))] == ["review:f:fourth"]


# -- 7. bounded history: deduplication without resurrection --------------------------------------------------------

def test_settled_history_is_bounded_and_never_resurrected(store: StateStore) -> None:
    for i in range(SETTLED_KEEP + 15):
        observe(store, SCOPE, obs(i, T0 + i), now=T0 + i)
    clear(store, SCOPE, actor="operator", reason="test", now=T0 + 500, apply=True)
    scope = scope_of(store)
    assert len(scope["observations"]) == SETTLED_KEEP and scope["generation"] == SETTLED_KEEP + 15
    assert reconcile(store, [(SCOPE, obs(i, T0 + i)) for i in range(SETTLED_KEEP + 15)], now=T0 + 600)[
        "recorded"] == 0                                                 # pruned or kept: none comes back
    assert view(scope_of(store), T0 + 600).state == AVAILABLE


def test_expired_unsettled_history_is_bounded_but_an_active_cooldown_is_never_lost(
        store: StateStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subscription_availability, "EXPIRED_KEEP", 6)
    keep = subscription_availability.EXPIRED_KEEP
    for i in range(keep + 10):
        observe(store, SCOPE, obs(i, T0 + i * 1000), now=T0 + i * 1000)
    now = T0 + 10_000_000
    observe(store, SCOPE, obs("prune", now - 1), now=now)
    scope = scope_of(store)
    assert len([o for o in scope["observations"] if o["until_epoch"] <= now]) == keep
    assert scope["fold_epoch"] > T0 and view(scope, now + 900).state == PROBE_DUE
    assert observe(store, SCOPE, obs(0, T0), now=now) == "folded"       # a dropped, expired one is not re-added
    active_late = obs("old-but-active", T0 + 500, reset=now + 3600)   # observed long ago, reset still ahead...
    active_late["until_epoch"], active_late["until"] = now + 3660, "2026-12-31T00:00:00Z"
    assert observe(store, SCOPE, active_late, now=now) == "recorded"    # ...an active cooldown is always kept
    assert view(scope_of(store), now + 100).state == COOLING
    assert len(scope_of(store)["history"]) <= HISTORY_KEEP


# -- 8. the strict reader fails closed -------------------------------------------------------------------------------

def _raw(store: StateStore) -> dict[str, Any]:
    return json.loads((directory(store.root) / "availability.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("damage", ["json", "unknown-field", "schema", "scope-id", "identity", "generation", "until"])
def test_an_unreadable_or_invalid_record_fails_closed(store: StateStore, damage: str) -> None:
    cooled(store)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900)
    path, raw = directory(store.root) / "availability.json", _raw(store)
    scope = raw["scopes"][SCOPE]
    if damage == "json":
        path.write_text("{ torn", encoding="utf-8")
    else:
        if damage == "unknown-field":
            raw["extra"] = 1
        elif damage == "schema":
            raw["schema_version"] = 2
        elif damage == "scope-id":
            raw["scopes"]["someone@example.invalid"] = raw["scopes"].pop(SCOPE)
        elif damage == "identity":
            scope["probe"]["reserver"] = {"pid": "x"}
        elif damage == "generation":
            scope["observations"][0]["generation"] = 99
        else:
            scope["observations"][0]["until_epoch"] = scope["observations"][0]["observed_epoch"]
        atomic_write_json(path, raw)
    for call in (lambda: held(store, SCOPE, now=T0), lambda: observe(store, SCOPE, obs("x", T0), now=T0),
                 lambda: admit(store, SCOPE, "task:t:L5", component="task", subject="t", now=T0),
                 lambda: release(store, SCOPE, "task:t:L4", "success", now=T0)):
        with pytest.raises(StateDirError):
            call()


# -- 9. rebuild (operator recovery of an unreadable record) ----------------------------------------------------------

def _corrupt(store: StateStore) -> None:
    (directory(store.root) / "availability.json").write_text("{ torn", encoding="utf-8")


def test_rebuild_replays_the_events_and_never_resurrects(store: StateStore) -> None:
    cooled(store)
    clear(store, SCOPE, actor="operator", reason="upgrade", now=T0 + 100, apply=True)
    observe(store, SCOPE, obs("active", T0 + 150, reset=T0 + 9000), now=T0 + 150)
    assert rebuild(store, [], now=T0 + 200)["problem"]                    # readable: never rebuilt
    _corrupt(store)
    items = [(SCOPE, obs("first", T0)), (SCOPE, obs("from-a-component", T0 + 160))]
    preview = rebuild(store, items, now=T0 + 200)
    assert not preview["applied"] and preview["scopes"]["claude-code #aaaaaaaa"]["state"] == COOLING
    done = rebuild(store, items, now=T0 + 200, apply=True, quiescent=True)
    assert done["applied"] and (directory(store.root) / done["aside"]).exists()
    record = load(store)
    scope = record.scopes[SCOPE]
    assert record.rebuilt_epoch == T0 + 200 and scope["floor_epoch"] == T0 + 100
    assert [(o["id"], o["generation"]) for o in subscription_availability.counted(scope)] == [
        ("review:f:active", 2), ("review:f:from-a-component", 3)]   # original generation kept; the cleared one gone
    assert view(scope, T0 + 200, record.rebuilt_epoch).until == T0 + 9060 and kinds(store)[-1] == "subscription-rebuilt"


def test_rebuild_never_infers_available_from_incomplete_evidence(store: StateStore) -> None:
    cooled(store)
    path = store.root / "events.jsonl"
    path.write_text("".join(line + "\n" for line in path.read_text(encoding="utf-8").splitlines()
                            if "subscription-observed" not in line), encoding="utf-8")   # the mirror lines are lost
    _corrupt(store)
    rebuild(store, [], now=T0 + 2000, apply=True, quiescent=True)
    record = load(store)
    assert view(record.scopes.get(SCOPE), T0 + 2000, record.rebuilt_epoch).state == PROBE_DUE
    assert held(store, OTHER, "task:t:L1", now=T0 + 2000).verdict == PROBE   # a scope nothing mentions: one probe
    assert admit(store, SCOPE, "task:t:L1", component="task", subject="t", now=T0 + 2001).verdict == PROBE
    assert held(store, SCOPE, "task:t:L2", now=T0 + 2002).verdict == DEFER  # still never a second probe
    assert release(store, SCOPE, "task:t:L1", "success", now=T0 + 2003) == "resolved"
    assert held(store, SCOPE, "task:t:L2", now=T0 + 2004).verdict == ALLOW  # verified again after the rebuild
    assert held(store, OTHER, "task:t:L1", now=T0 + 2004).verdict == PROBE  # the other one still needs its own


def test_rebuild_waits_for_a_live_probe_and_then_restores_its_reservation(store: StateStore, sleeper: Any) -> None:
    cooled(store)
    tag = f"live-tag-{os.getpid()}"                                       # unique: tags are looked up host-wide
    proc, _identity = sleeper(tag)
    admit(store, SCOPE, "task:t:L4", component="task", subject="t", now=T0 + 900, process=dead_identity(sleeper),
          tags=[[TAG, tag]])
    _corrupt(store)
    refused = rebuild(store, [], now=T0 + 950, apply=True, quiescent=True)
    assert not refused["applied"] and refused["live"] == ["task:t:L4"]  # its tagged process lives: never invalidated
    proc.kill()
    proc.wait()
    rebuild(store, [], now=T0 + 950, apply=True, quiescent=True)
    assert scope_of(store)["probe"]["holder"] == "task:t:L4"             # the reservation is replayed as it was
    assert recover_probes(store, now=T0 + 960)[0]["status"] == "abandoned"  # and released by the usual recovery


def test_rebuild_record_replays_recoveries_and_clear_intents() -> None:
    old = {**obs("old", T0 + 10), "generation": 1}
    events = [{"kind": "subscription-observed", "scope": SCOPE, "observation": old},
              {"kind": "subscription-recovered", "scope": SCOPE, "before_epoch": T0 + 50, "generation": 1,
               "holder": "task:t:L1"},
              {"kind": "subscription-clear-requested", "scope": OTHER, "before_epoch": T0 + 70, "request": "r9",
               "generation": 0, "actor": "operator", "reason": "upgrade"},
              {"kind": "subscription-observed", "scope": SCOPE, "observation": {"id": "malformed"}},
              {"kind": "subscription-recovered", "scope": "bad", "before_epoch": 1.0, "generation": 1}]
    record = rebuild_record(events, [(SCOPE, obs("old", T0 + 10)), (OTHER, obs("old", T0 + 60)),
                                     (OTHER, obs("new", T0 + 80))], now=T0 + 100)
    assert subscription_availability.counted(record.scopes[SCOPE]) == []
    assert record.scopes[SCOPE]["resolved"]["holder"] == "task:t:L1"
    assert [o["id"] for o in subscription_availability.counted(record.scopes[OTHER])] == ["review:f:new"]
    assert AvailabilityRecord.from_dict(json.loads(json.dumps(record.to_dict()))).scopes == record.scopes


# -- 10. the operator commands -----------------------------------------------------------------------------------------

def test_status_and_clear_commands(store: StateStore, capsys: pytest.CaptureFixture[str]) -> None:
    base = ["--state-dir", str(store.root), "worker", "subscription"]
    assert cli_main([*base, "status"]) == 0
    out = capsys.readouterr().out
    assert "INACTIVE — worker.retry.subscription.shared is false" in out and "no scope recorded" in out
    now = time.time()
    observe(store, SCOPE, obs("first", now, reset=now + 3600), now=now)
    assert cli_main([*base, "status"]) == 0
    out = capsys.readouterr().out
    assert "claude-code #aaaaaaaa: COOLING until" in out and "reset reported by Claude Code" in out
    assert SCOPE not in out                                              # people see the redacted scope only
    assert cli_main([*base, "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scopes"][0]["state"] == COOLING
    assert cli_main([*base, "clear", "#aaaaaaaa", "--reason", "plan upgraded"]) == 0
    assert "dry run" in capsys.readouterr().out and view(scope_of(store), time.time()).state == COOLING
    assert cli_main([*base, "clear", "#bbbbbbbb", "--reason", "x", "--apply"]) == 1   # no such scope
    assert cli_main([*base, "clear", "aaaa", "--reason", "x", "--apply"]) == 1        # too short to name one
    capsys.readouterr()
    assert cli_main([*base, "clear", "claude-code #aaaaaaaa", "--reason", "plan upgraded", "--apply"]) == 0
    assert "cleared" in capsys.readouterr().out
    cleared = scope_of(store)["cleared"]
    assert cleared["reason"] == "plan upgraded" and cleared["actor"].startswith("operator (")
    assert view(scope_of(store), time.time()).state == AVAILABLE


# -- 11. two processes race for the probe -----------------------------------------------------------------------------

RACER = """
import sys
from feature_coordinator.store import StateStore
from feature_coordinator.subscription_ledger import admit
store = StateStore(__import__("pathlib").Path(sys.argv[1]))
print(admit(store, sys.argv[2], sys.argv[3], component="task", subject="race", now=float(sys.argv[4])).verdict)
"""


def test_two_processes_racing_for_the_probe_get_exactly_one(store: StateStore) -> None:
    cooled(store)
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    racers = [subprocess.Popen([sys.executable, "-c", RACER, str(store.root), SCOPE, f"task:t{n}:L1", str(T0 + 900)],  # pylint: disable=consider-using-with
                               env=env, stdout=subprocess.PIPE, text=True) for n in range(4)]
    verdicts = sorted(p.communicate(timeout=60)[0].strip() for p in racers)
    assert verdicts == [DEFER, DEFER, DEFER, PROBE] and kinds(store).count("subscription-probe-reserved") == 1
