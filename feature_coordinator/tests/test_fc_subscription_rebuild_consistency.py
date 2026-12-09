"""Issue #104 — the PR #105 final focused review: (1) the generation counter a rebuild restores from an incomplete event
history — never below a surviving clear, recovery or reservation, so a newer limit is never taken for a settled one —
and the record check that refuses an inconsistent counter; (2) the rebuild's quiescence — the original record's own
reservations, a run admitted whose CLI has not started yet, ambiguous ownership (fail closed) and the operator's
confirmation that the Worker is paused and stopped.
Deterministic: explicit clocks; real processes only where liveness is the subject. No model, no CLI login.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any, Iterator

import pytest

from feature_coordinator.autonomy import ServiceRecord, write_control
from feature_coordinator.cli import main as cli_main
from feature_coordinator.errors import StateDirError
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.store import StateStore
from feature_coordinator.subscription_availability import (
    COOLING, DEFER, AvailabilityRecord, new_scope, observation, scope_problem, view,
)
from feature_coordinator.subscription_ledger import (
    admit, clear, complete_clears, live_runs, load, observe, rebuild, rebuild_record, release, start_probe,
)
from feature_coordinator.subscription_limit import SubscriptionLimit
from feature_coordinator.subscription_runs import admitted as admitted_run
from feature_coordinator.subscription_runs import run_evidence
from feature_coordinator.subscription_scope import directory

from test_fc_shared_reporting import snapshot
from test_fc_task_shared_availability import RESET, T0, TASK, bound_run, cool, scope_of
from test_fc_task_subscription import NOTICE

SCOPE = "cc1-" + "a" * 24
RUN_TAG = "FC_RUN_TAG"


def obs(name: str, at: float, *, until: float | None = None) -> dict[str, Any]:
    limit = SubscriptionLimit(NOTICE, "five_hour", until, "cli-epoch" if until else "", ("result.api_error",))
    return observation(limit, at, interval_seconds=900, obs_id=f"task:t:{name}", component="task", subject="t",
                       recorded_by="test")


def dead() -> dict[str, Any]:
    me = ProcessIdentity.current().to_dict()
    return {**me, "start_ticks": me["start_ticks"] + 1}


def record_file(store: StateStore) -> Any:
    return directory(store.root) / "availability.json"


def drop_events(store: StateStore, *kinds: str) -> None:
    """Lose the events.jsonl lines of *kinds* (an incomplete history)."""
    path = store.root / "events.jsonl"
    kept = [line for line in path.read_text(encoding="utf-8").splitlines(keepends=True)
            if json.loads(line).get("kind") not in kinds]
    path.write_text("".join(kept), encoding="utf-8")


@pytest.fixture
def sleeper() -> Iterator[Any]:
    """Real processes (optionally tagged); all are killed afterwards."""
    started: list[subprocess.Popen[bytes]] = []

    def start(tag: str = "") -> tuple[subprocess.Popen[bytes], dict[str, Any]]:
        env = {**os.environ, **({RUN_TAG: tag} if tag else {})}
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=env)  # pylint: disable=consider-using-with
        started.append(proc)
        identity = ProcessIdentity.of_pid(proc.pid)
        assert identity is not None
        return proc, identity.to_dict()
    yield start
    for proc in started:
        proc.kill()
        proc.wait()


def stop(proc: subprocess.Popen[bytes]) -> None:
    proc.kill()
    proc.wait()


# -- 1. the generation counter of a rebuilt scope ----------------------------------------------------------------------

def test_a_surviving_clear_restores_the_counter_and_a_newer_limit_cools() -> None:
    events = [{"kind": "subscription-clear-requested", "scope": SCOPE, "before_epoch": T0 + 100, "request": "r1",
               "generation": 3, "actor": "operator", "reason": "upgrade"}]   # the 3 observations' events were lost
    record = rebuild_record(events, [(SCOPE, obs("new", T0 + 200, until=T0 + 5000))], now=T0 + 300)
    scope = record.scopes[SCOPE]
    assert scope["cleared"]["generation"] == 3 and scope["observations"][0]["generation"] == 4
    assert view(scope, T0 + 300).state == COOLING and scope_problem(scope) == ""


def test_a_surviving_recovery_restores_the_counter() -> None:
    events = [{"kind": "subscription-recovered", "scope": SCOPE, "before_epoch": T0 + 100, "generation": 5,
               "holder": "task:t:L1"}]
    record = rebuild_record(events, [(SCOPE, obs("new", T0 + 200, until=T0 + 5000))], now=T0 + 300)
    scope = record.scopes[SCOPE]
    assert scope["generation"] == 6 and scope["observations"][0]["generation"] == 6
    assert view(scope, T0 + 300).state == COOLING


def test_a_surviving_reservation_restores_the_counter_and_stays_bound() -> None:
    probe = {"holder": "task:t:L2", "component": "task", "subject": "t", "generation": 4, "granted_at": "x",
             "granted_epoch": T0 + 100, "reserver": dead(), "tags": [], "started": None}
    events = [{"kind": "subscription-probe-reserved", "scope": SCOPE, "holder": "task:t:L2", "probe": probe}]
    record = rebuild_record(events, [(SCOPE, obs("other", T0 + 200, until=T0 + 5000))], now=T0 + 300)
    scope = record.scopes[SCOPE]
    assert scope["probe"]["holder"] == "task:t:L2" and scope["probe"]["generation"] == 4  # the binding survives
    assert scope["observations"][0]["generation"] == 5 and view(scope, T0 + 300).state == COOLING


@pytest.mark.parametrize("kind", ["subscription-probe-released", "subscription-probe-abandoned"])
def test_a_surviving_probe_end_restores_the_counter(kind: str) -> None:
    events = [{"kind": kind, "scope": SCOPE, "holder": "task:t:L3", "generation": 7, "outcome": "inconclusive"}]
    assert rebuild_record(events, [], now=T0).scopes[SCOPE]["generation"] == 7


def test_newer_surviving_observations_stay_and_settled_ones_never_return() -> None:
    old, newer = {**obs("old", T0 + 10), "generation": 2}, {**obs("newer", T0 + 200, until=T0 + 5000), "generation": 4}
    events = [{"kind": "subscription-clear-requested", "scope": SCOPE, "before_epoch": T0 + 100, "request": "r1",
               "generation": 3, "actor": "operator", "reason": "upgrade"},
              {"kind": "subscription-observed", "scope": SCOPE, "observation": newer}]
    record = rebuild_record(events, [(SCOPE, old)], now=T0 + 300)        # the settled one, offered as evidence
    scope = record.scopes[SCOPE]
    assert [o["id"] for o in scope["observations"]] == ["task:t:newer"] and scope["generation"] == 4
    assert view(scope, T0 + 300).state == COOLING


@pytest.mark.parametrize("field", ["resolved", "cleared", "probe"])
def test_a_settlement_or_reservation_beyond_the_counter_is_refused(store: StateStore, field: str) -> None:
    scope = new_scope()
    if field == "probe":
        scope["probe"] = {"holder": "task:t:L1", "component": "task", "subject": "t", "generation": 2,
                          "granted_at": "x", "granted_epoch": T0, "reserver": dead(), "tags": [], "started": None}
    elif field == "resolved":
        scope["resolved"] = {"generation": 2, "before_epoch": T0, "at": "x", "holder": "task:t:L1"}
    else:
        scope["cleared"] = {"generation": 2, "before_epoch": T0, "at": "x", "actor": "o", "reason": "r",
                            "request": "q"}
    assert "beyond the scope's" in scope_problem(scope)
    scope["generation"] = 2
    assert scope_problem(scope) == ""
    scope["generation"] = 1
    with store.transaction():
        store.save_record("subscription", AvailabilityRecord(scopes={SCOPE: scope}, updated_at="x"))
    with pytest.raises(StateDirError, match="beyond the scope's"):
        load(store)


def test_a_clear_completed_into_a_lower_counter_raises_it(store: StateStore) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 9000)
    with store.transaction():   # an intent of a later generation (recorded before a rebuild lowered nothing visible)
        store.append_event("subscription-clear-requested", scope=scope, request="r7", before_epoch=T0 + 50,
                           generation=4, actor="operator", reason="upgrade")
    assert complete_clears(store, now=T0 + 60) == ["r7"]
    entry = load(store).scopes[scope]                                    # still readable: the counter followed
    assert entry["generation"] == 4 and entry["cleared"]["generation"] == 4
    assert observe(store, scope, obs("later", T0 + 70, until=T0 + 9000), now=T0 + 70) == "recorded"
    assert load(store).scopes[scope]["observations"][-1]["generation"] == 5


def test_a_newer_bound_limit_rebuilt_over_a_lost_history_stays_cooling(store: StateStore) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 9000)                                        # generation 1 …
    clear(store, scope, actor="operator (o)", reason="plan upgraded", now=T0 - 100, apply=True)  # … cleared
    bound_run(store)                                     # a task run's CLI reported a NEWER limit at T0, then died
    drop_events(store, "subscription-observed")          # the observation's events.jsonl line is lost
    record_file(store).write_text("{ torn", encoding="utf-8")
    result = rebuild(store, now=T0 + 60, apply=True, quiescent=True, reason="disk error",
                     evidence=lambda events: run_evidence(store, events, interval_seconds=900, now=T0 + 60))
    assert result["applied"] and result["evidence"] == 1
    entry = load(store).scopes[scope]
    [found] = [o for o in entry["observations"] if o["id"] == f"task:{TASK}:{TASK}.r1"]
    assert found["generation"] == 2 > entry["cleared"]["generation"] == 1  # above the clear: never settled by it
    assert view(entry, T0 + 60, load(store).rebuilt_epoch).state == COOLING
    assert admit(store, scope, "task:t:L9", component="task", subject="t", now=T0 + 60).verdict == DEFER
    assert view(entry, RESET + 30, load(store).rebuilt_epoch).state == COOLING  # until the CLI's reset (+ margin)


# -- 2. quiescence -----------------------------------------------------------------------------------------------------

def test_an_admitted_run_whose_cli_has_not_started_yet_is_live(store: StateStore, sleeper: Any) -> None:
    proc, launcher = sleeper()                                           # the launching process, no tagged child yet
    with store.transaction():
        admitted_run(store, component="task", holder="task:t:L1", scope=SCOPE, run="runs/t.r1",
                     tag=[RUN_TAG, "tag-not-started"], model=None, obs_id="task:t:t.r1", subject="t",
                     process=launcher)
    assert live_runs(store.events(), []) == ["task:t:L1"]
    stop(proc)
    assert live_runs(store.events(), []) == []                           # it died before starting the CLI


def test_an_admitted_run_without_a_judgeable_launcher_is_live(store: StateStore) -> None:
    with store.transaction():
        store.append_event("subscription-run-admitted", component="task", holder="task:t:L1", scope=SCOPE,
                           run="runs/t.r1", tag=[RUN_TAG, "tag-x"], model=None, observation="task:t:t.r1", subject="t")
        store.append_event("subscription-run-admitted", component="task", holder="task:t:L2", scope=SCOPE,
                           run="runs/t.r2", tag=[RUN_TAG, "tag-y"], model=None, observation="task:t:t.r2", subject="t",
                           process={"pid": "nonsense"})
    assert live_runs(store.events(), []) == ["task:t:L1", "task:t:L2"]  # ambiguous ownership: fail closed


def test_a_launcher_or_probe_that_cannot_be_judged_is_live(store: StateStore) -> None:
    with store.transaction():
        admitted_run(store, component="task", holder="task:t:L1", scope=SCOPE, run="runs/t.r1",
                     tag=[RUN_TAG, "tag-z"], model=None, obs_id="task:t:t.r1", subject="t", process=dead())
    assert live_runs(store.events(), []) == []
    assert live_runs(store.events(), [], alive=lambda _identity: None) == ["task:t:L1"]
    probe = {"holder": "task:t:L2", "component": "task", "subject": "t", "generation": 0, "granted_at": "x",
             "granted_epoch": T0, "reserver": dead(), "tags": [], "started": None}
    assert live_runs([], [probe]) == []
    assert live_runs([], [probe], alive=lambda _identity: None) == ["task:t:L2"]  # `unknown`: fail closed


def test_a_reserved_probe_not_started_yet_is_live_while_its_reserver_lives(store: StateStore, sleeper: Any) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 9000)
    proc, reserver = sleeper()
    assert admit(store, scope, "task:t:L1", component="task", subject="t", now=T0, process=reserver).verdict == "probe"
    probes = [load(store).scopes[scope]["probe"]]
    assert live_runs([], probes) == ["task:t:L1"]
    stop(proc)
    assert live_runs([], probes) == []
    assert live_runs([], [{**probes[0], "reserver": {"pid": 1}}]) == ["task:t:L1"]  # not sound: fail closed
    assert live_runs([], ["garbage"]) == ["an unreadable reservation"]
    no_owner = {k: v for k, v in probes[0].items() if k != "reserver"}  # its ownership is simply not recorded
    assert live_runs([], [no_owner]) == ["task:t:L1"]                    # never judged as an abandoned one


def test_a_readable_records_live_probe_blocks_a_key_replacement(store: StateStore, sleeper: Any) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 9000)
    tag = f"tag-probe-{os.getpid()}"                                     # unique: tags are looked up host-wide
    proc, process = sleeper(tag=tag)
    assert admit(store, scope, "task:t:L1", component="task", subject="t", now=T0, process=dead()).verdict == "probe"
    assert start_probe(store, scope, "task:t:L1", now=T0 + 1, process=process, tags=[[RUN_TAG, tag]])
    drop_events(store, "subscription-probe-reserved", "subscription-probe-started")  # the history lost them
    (directory(store.root) / "scope.key").unlink()                       # the key is lost: --new-key would drop it
    before = snapshot(store.root)
    refused = rebuild(store, now=T0 + 2, apply=True, quiescent=True, reason="key lost", new_key=True)
    assert not refused["applied"] and refused["live"] == ["task:t:L1"] and snapshot(store.root) == before
    stop(proc)
    assert rebuild(store, now=T0 + 3, apply=True, quiescent=True, reason="key lost", new_key=True)["applied"]


def test_an_unreadable_records_own_reservation_is_inspected(store: StateStore, sleeper: Any) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 9000)
    proc, reserver = sleeper()
    assert admit(store, scope, "task:t:L1", component="task", subject="t", now=T0, process=reserver).verdict == "probe"
    drop_events(store, "subscription-probe-reserved")
    raw = json.loads(record_file(store).read_text(encoding="utf-8"))
    raw["revision"] = -1                                                 # parses, but is not a valid record
    record_file(store).write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(StateDirError):
        load(store)
    assert rebuild(store, now=T0 + 2)["live"] == ["task:t:L1"]           # the dry run reports it too
    assert not rebuild(store, now=T0 + 2, apply=True, quiescent=True, reason="disk error")["applied"]
    stop(proc)
    assert rebuild(store, now=T0 + 3, apply=True, quiescent=True, reason="disk error")["applied"]


def test_an_unreadable_records_malformed_reservation_fails_closed(store: StateStore) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 9000)
    raw = json.loads(record_file(store).read_text(encoding="utf-8"))
    raw["scopes"][scope]["probe"] = {"holder": "task:t:L1", "reserver": "?"}
    record_file(store).write_text(json.dumps(raw), encoding="utf-8")
    assert rebuild(store, now=T0 + 2)["live"] == ["task:t:L1"]


def test_applying_a_rebuild_needs_the_operators_quiescence_confirmation(store: StateStore) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 9000)
    record_file(store).write_text("{ torn", encoding="utf-8")
    before = snapshot(store.root)
    refused = rebuild(store, now=T0, apply=True, reason="disk error")
    assert not refused["applied"] and "--quiescent" in refused["problem"] and snapshot(store.root) == before
    assert not rebuild(store, now=T0).get("problem")                     # a dry run needs no confirmation
    base = ["--state-dir", str(store.root), "worker", "subscription", "rebuild", "--reason", "disk error"]
    assert cli_main([*base, "--apply"]) == 1 and snapshot(store.root) == before


def test_the_command_refuses_while_the_worker_runs_or_is_not_paused(store: StateStore, sleeper: Any,
                                                                    capsys: pytest.CaptureFixture[str]) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 9000)
    record_file(store).write_text("{ torn", encoding="utf-8")
    proc, service = sleeper()
    with store.transaction():
        store.save_record("service", ServiceRecord(worker_id="worker-test", identity=service))
    write_control(store, pause=True)
    base = ["--state-dir", str(store.root), "worker", "subscription", "rebuild", "--reason", "disk error"]
    before = snapshot(store.root)
    assert cli_main([*base, "--apply", "--quiescent"]) == 1 and snapshot(store.root) == before
    assert "is running" in capsys.readouterr().out
    stop(proc)
    write_control(store, pause=False)
    before = snapshot(store.root)
    assert cli_main([*base, "--apply", "--quiescent"]) == 1 and snapshot(store.root) == before
    assert "not paused" in capsys.readouterr().out
    write_control(store, pause=True)
    with store.transaction():
        store.save_record("service", ServiceRecord(worker_id="worker-test", identity={"pid": "?"}, revision=1))
    before = snapshot(store.root)
    assert cli_main([*base, "--apply", "--quiescent"]) == 1 and snapshot(store.root) == before
    assert "is running" in capsys.readouterr().out                       # an identity that cannot be judged
    with store.transaction():
        store.save_record("service", ServiceRecord(worker_id="worker-test", identity=dead(), revision=2))
    assert cli_main([*base, "--apply", "--quiescent"]) == 0 and "rebuilt" in capsys.readouterr().out
    assert release(store, scope, "task:t:none", "success", now=T0) == "unknown"  # readable again
