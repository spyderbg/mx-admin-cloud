"""Issue #104 — the PR #105 review corrections: a rebuild that never leaves the shared record missing or permissive, the
scope key's dependency on durable state (never regenerated behind existing cooldowns), the operator's rebuild with the
run-bound component evidence, concurrent rebuilds decided under the coordinator lock, and `clear` resolving its scope
under the lock with redacted output.
Deterministic: explicit clocks and fault injection at every persistence boundary; real processes only where a run's
liveness is the subject. No model, no CLI login.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import pytest

from feature_coordinator import subscription_commands, subscription_ledger
from feature_coordinator.service_commands import health_report
from feature_coordinator.cli import main as cli_main
from feature_coordinator.errors import StateDirError
from feature_coordinator.issue_sync import SimulatedCrash
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.model import TaskState
from feature_coordinator.store import StateStore
from feature_coordinator.subscription_availability import ALLOW, DEFER, PROBE, observation
from feature_coordinator.subscription_ledger import (
    admit, clear, held, initialize, load, observe, rebuild, scope_for, start_probe,
)
from feature_coordinator.subscription_limit import TASK_EVIDENCE_EVENT, SubscriptionLimit
from feature_coordinator.subscription_report import shared_view
from feature_coordinator.subscription_runs import admitted as admitted_run
from feature_coordinator.subscription_runs import settled as admitted_settled
from feature_coordinator.subscription_runs import run_evidence
from feature_coordinator.subscription_scope import (
    SubscriptionKeyError, account_identity, directory, key_check, redacted, write_key,
)
from feature_coordinator.task_availability import SubscriptionDeferredError
from feature_coordinator.workflow import TaskSpec

from test_fc_shared_reporting import enabled, snapshot
from test_fc_task_shared_availability import agent  # noqa: F401  # pylint: disable=unused-import  # a fixture
from test_fc_task_shared_availability import (
    API_WRITE, DEFAULT_ACCOUNT, RESET, T0, TASK, SharedRig, bound_run, cool, scope_of, sessions, shared_config, steer,
    state_is,
)
from test_fc_task_subscription import NOTICE

STATUS = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", **DEFAULT_ACCOUNT}
RUN_TAG = "FC_RUN_TAG"


def key_file(store: StateStore) -> Path:
    return directory(store.root) / "scope.key"


def record_file(store: StateStore) -> Path:
    return directory(store.root) / "availability.json"


def corrupt(store: StateStore) -> None:
    record_file(store).write_text("{ torn", encoding="utf-8")


def asides(store: StateStore, name: str = "availability.json") -> list[bytes]:
    return [p.read_bytes() for p in sorted(directory(store.root).glob(f"{name}.aside-*"))]


def closed(store: StateStore, scope: str, now: float) -> bool:
    """A covered launch of *scope* may not start: deferred, or the state fails closed."""
    try:
        return held(store, scope, now=now).verdict == DEFER
    except StateDirError:
        return True


def limited(reset: float | None = RESET) -> SubscriptionLimit:
    return SubscriptionLimit(NOTICE, "five_hour", reset, "cli-epoch" if reset else "", ("result.api_error",))


def rebuild_cli(store: StateStore, *extra: str) -> int:
    return cli_main(["--state-dir", str(store.root), "worker", "subscription", "rebuild", "--reason", "disk error",
                     *extra])


def task_evidence(store: StateStore, scope: str, at: float, *, crash: bool) -> dict[str, Any]:
    """A task run's trusted limit as its launch process records it: the shared record first (whose events.jsonl line
    a crash loses when *crash*), then the Issue #100 evidence event carrying the scope and the observation id."""
    entry = observation(limited(), at, interval_seconds=900, obs_id=f"task:{TASK}:{TASK}.r1", component="task",
                        subject=f"{TASK} (L1)", recorded_by="launch")
    if crash:
        with pytest.raises(SimulatedCrash):
            observe(store, scope, entry, now=at, faults={"crash-after-subscription-observed"})
    else:
        observe(store, scope, entry, now=at)
    with store.transaction():
        store.append_event(TASK_EVIDENCE_EVENT, task=TASK, role="backend", runner="claude", step="",
                           provider="native-cli", status="failed", run=f"{TASK}.r1",
                           subscription_limit=limited().to_dict(), scope=scope, observation=entry["id"],
                           observed_epoch=entry["observed_epoch"])
    return entry


def dead() -> dict[str, Any]:
    """A process identity that is not alive (this PID, another start time)."""
    me = ProcessIdentity.current().to_dict()
    return {**me, "start_ticks": me["start_ticks"] + 1}


@pytest.fixture
def tagged_sleeper() -> Iterator[Any]:
    started: list[subprocess.Popen[bytes]] = []

    def start(tag: str) -> None:
        env = {**os.environ, RUN_TAG: tag}
        started.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=env))  # pylint: disable=consider-using-with
    yield start
    for proc in started:
        proc.kill()
        proc.wait()


# -- Finding 1: an interrupted rebuild ---------------------------------------------------------------------------------

@pytest.mark.parametrize("fault", ["crash-after-rebuild-aside", "crash-after-rebuild-record"])
def test_an_interrupted_rebuild_never_leaves_the_record_missing_or_permissive(store: StateStore, fault: str) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    corrupt(store)
    with pytest.raises(SimulatedCrash):
        rebuild(store, now=T0 + 10, apply=True, quiescent=True, reason="disk error", faults={fault})
    restarted = StateStore(store.root)                                   # a restart after the crash
    assert record_file(restarted).exists() and asides(restarted) == [b"{ torn"]  # the original is kept first
    assert closed(restarted, scope, T0 + 20)                             # never an empty, permissive record
    if fault == "crash-after-rebuild-aside":
        with pytest.raises(StateDirError):
            load(restarted)                                              # still the unreadable original: fail closed
    else:
        assert load(restarted).rebuilt_epoch == T0 + 10                  # the complete rebuilt record
    again = rebuild(restarted, now=T0 + 30, apply=True, quiescent=True, reason="again")
    assert again["applied"] is (fault == "crash-after-rebuild-aside")
    assert held(restarted, scope, now=T0 + 40).verdict == DEFER          # the cooldown survived
    assert len(load(restarted).scopes[scope]["observations"]) == 1


def test_a_missing_record_of_initialized_state_fails_closed_until_rebuilt(store: StateStore) -> None:
    scope = scope_of(store)
    entry = cool(store, scope, T0, reset=T0 + 3600)
    record_file(store).unlink()                                          # e.g. deleted, or lost with a disk
    with pytest.raises(StateDirError, match="missing although its scope key exists"):
        load(store)
    with pytest.raises(StateDirError):
        scope_of(store)                                                  # the authoritative boundary fails closed
    assert closed(store, scope, T0 + 5) and not record_file(store).exists()
    view = shared_view(store, enabled(), T0 + 5)
    assert not view["healthy"] and view["attention"][0]["kind"] == "unreadable"
    result = rebuild(store, now=T0 + 10, apply=True, quiescent=True, reason="record lost")
    assert result["applied"] and result["aside"] == ""                  # nothing to keep: no original
    [found] = load(store).scopes[scope]["observations"]
    assert (found["id"], found["until_epoch"]) == (entry["id"], entry["until_epoch"])
    assert held(store, scope, now=T0 + 20).verdict == DEFER


def test_a_first_initialization_writes_the_record_before_its_key(store: StateStore) -> None:
    assert not load(store).scopes and not directory(store.root).exists()  # reading creates nothing
    scope = scope_of(store)
    raw = store.load_record("subscription", "availability")
    key = key_file(store).read_bytes()
    assert raw is not None and raw["scopes"] == {} and raw["key_check"] == key_check(key)
    [event] = [e for e in store.events() if e["kind"] == "subscription-initialized"]
    assert event["key_check"] == raw["key_check"] and key.hex() not in json.dumps(store.events())
    assert held(store, scope, now=T0).verdict == ALLOW


def test_an_interrupted_initialization_is_completed_with_a_new_key(store: StateStore) -> None:
    with pytest.raises(SimulatedCrash):
        initialize(store, faults={"crash-after-subscription-initialized"})
    assert record_file(store).exists() and not key_file(store).exists()
    assert not load(store).scopes                                      # nothing depended on the lost key
    scope = scope_of(store)                                              # completes the initialization
    checks = [e["key_check"] for e in store.events() if e["kind"] == "subscription-initialized"]
    assert len(checks) == 2 and checks[-1] == load(store).key_check == key_check(key_file(store).read_bytes())
    assert held(store, scope, now=T0).verdict == ALLOW


def test_record_and_key_missing_with_earlier_state_never_start_over(store: StateStore) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    record_file(store).unlink()
    key_file(store).unlink()
    with pytest.raises(SubscriptionKeyError, match="events.jsonl records earlier shared state"):
        load(store)
    with pytest.raises(SubscriptionKeyError):
        scope_of(store)
    assert not key_file(store).exists() and not record_file(store).exists()
    shutil.rmtree(directory(store.root))                                 # the whole directory gone: still reported
    view = shared_view(store, enabled(), T0 + 5)
    assert not view["healthy"] and view["attention"][0]["kind"] == "key"


def test_a_record_written_before_its_key_check_existed_adopts_the_present_key(store: StateStore) -> None:
    scope = scope_of(store)
    raw = store.load_record("subscription", "availability")
    assert raw is not None
    raw.pop("key_check")
    record_file(store).write_text(json.dumps(raw), encoding="utf-8")      # an earlier record: no fingerprint
    assert load(store).key_check == ""
    cool(store, scope, T0, reset=T0 + 3600)                              # its next write records the key's fingerprint
    assert load(store).key_check == key_check(key_file(store).read_bytes())
    key_file(store).unlink()
    write_key(store.root, b"\x03" * 32)
    with pytest.raises(SubscriptionKeyError, match="not the key"):
        load(store)


def test_a_record_set_aside_is_never_mistaken_for_a_first_initialization(store: StateStore) -> None:
    directory(store.root).mkdir(mode=0o700)
    (directory(store.root) / "availability.json.aside-2026-12-07T000000Z").write_text("{ torn", encoding="utf-8")
    with pytest.raises(StateDirError, match="set aside"):
        load(store)


# -- Finding 2: a missing scope key ------------------------------------------------------------------------------------

def test_a_missing_key_is_never_regenerated_behind_an_existing_cooldown(store: StateStore) -> None:
    scope = scope_of(store)
    entry = cool(store, scope, T0, reset=T0 + 3600)
    backup = key_file(store).read_bytes()
    key_file(store).unlink()
    for st in (store, StateStore(store.root)):                           # also after a restart
        with pytest.raises(SubscriptionKeyError, match="never regenerated automatically"):
            load(st)
        for create in (False, True):
            with pytest.raises(SubscriptionKeyError):
                scope_for(st, account_identity(STATUS), create=create)
        assert not key_file(st).exists() and closed(st, scope, T0 + 5)
    view = shared_view(store, enabled(), T0 + 5)
    item = view["attention"][0]
    assert not view["healthy"] and len(view["attention"]) == 1 and item["kind"] == "key"
    assert "restore the scope key from the backup" in item["action"] and "--new-key" in item["action"]
    assert scope not in json.dumps(view) and backup.hex() not in json.dumps(view)
    write_key(store.root, backup)                                        # the operator restores the matching backup
    assert scope_of(store) == scope and held(store, scope, now=T0 + 5).verdict == DEFER  # the cooldown is preserved
    assert [o["id"] for o in load(store).scopes[scope]["observations"]] == [entry["id"]]


def test_a_missing_key_is_detected_from_the_record_alone(store: StateStore) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    (store.root / "events.jsonl").unlink()                               # no event names the scope any more
    key_file(store).unlink()
    with pytest.raises(SubscriptionKeyError, match="holds 1 scope"):
        load(store)
    with pytest.raises(SubscriptionKeyError):
        scope_of(store)
    assert not key_file(store).exists()


@pytest.mark.parametrize("damage", ["another key", "group readable"])
def test_another_or_an_unprotected_key_fails_closed(store: StateStore, damage: str) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    if damage == "another key":
        key_file(store).unlink()
        write_key(store.root, b"\x01" * 32)
    else:
        key_file(store).chmod(0o640)
    with pytest.raises(SubscriptionKeyError, match="not the key" if damage == "another key" else "unreadable"):
        load(store)
    assert closed(store, scope, T0 + 5)


def test_a_run_bound_under_a_lost_key_also_keeps_it_from_being_regenerated(store: StateStore) -> None:
    scope = scope_of(store)                                              # the record holds no scope yet
    with store.transaction():
        admitted_run(store, component="task", holder="task:t:L1", scope=scope, run="runs/t.r1",
                     tag=[RUN_TAG, "tag-00000001"], model=None, obs_id="task:t:t.r1", subject="t")
    key_file(store).unlink()
    with pytest.raises(SubscriptionKeyError, match="events.jsonl records subscription state under it"):
        load(store)
    with pytest.raises(SubscriptionKeyError):
        scope_of(store)
    assert not key_file(store).exists()


def test_a_lost_key_is_replaced_only_by_an_explicit_new_key_rebuild(store: StateStore,
                                                                     capsys: pytest.CaptureFixture[str]) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    old_record = record_file(store).read_bytes()
    key_file(store).unlink()
    assert rebuild_cli(store) == 1 and "restore the matching scope.key" in capsys.readouterr().out
    before = snapshot(store.root)
    assert rebuild_cli(store, "--new-key") == 0 and "dry run" in capsys.readouterr().out
    assert snapshot(store.root) == before                               # a dry run writes nothing
    assert rebuild_cli(store, "--new-key", "--apply", "--quiescent") == 0 and "rebuilt" in capsys.readouterr().out
    record = load(store)
    assert not record.scopes and record.rebuilt_epoch and asides(store) == [old_record]
    fresh = scope_of(store)
    assert fresh != scope and held(store, fresh, now=time.time()).verdict == PROBE  # every account probes again
    assert rebuild_cli(store, "--new-key") == 1 and "this one is sound" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["crash-after-rebuild-aside", "crash-after-rebuild-record", "crash-after-key-aside",
                                   "crash-after-subscription-initialized"])
def test_an_interrupted_new_key_rebuild_fails_closed_or_completes(store: StateStore, fault: str) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    key_file(store).unlink()
    write_key(store.root, b"\x02" * 32)                                  # a wrong key was restored
    with pytest.raises(SimulatedCrash):
        rebuild(store, now=T0 + 10, apply=True, quiescent=True, reason="key lost", new_key=True, faults={fault})
    restarted = StateStore(store.root)
    try:
        record = load(restarted)
        assert fault == "crash-after-subscription-initialized"          # only a completed replacement heals by itself
    except SubscriptionKeyError:                                         # fail closed: the operator runs it again
        assert fault != "crash-after-subscription-initialized"
        assert rebuild(restarted, now=T0 + 20, apply=True, quiescent=True, reason="again", new_key=True)["applied"]
        record = load(restarted)
    assert record.rebuilt_epoch and not record.scopes                    # never the old record with a new key
    fresh = scope_of(restarted)
    assert load(restarted).key_check == key_check(key_file(restarted).read_bytes())
    assert held(restarted, fresh, now=T0 + 30).verdict == PROBE and fresh != scope


def test_a_missing_key_defers_claude_code_tasks_only(repo: Path, state_dir: Path, agent: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    config = shared_config(agent)
    rig = SharedRig(repo, state_dir, config=config, monkeypatch=monkeypatch)
    store = rig.coord.store
    cool(store, scope_of(store), T0 - 5000)
    key_file(store).unlink()
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("view", "frontend", "View"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    assert rig.task("w4.view").state is TaskState.VERIFIED and sessions(agent) == 0  # Codex ran meanwhile
    assert "scope key" in rig.events("worker-state")[-2]["reason"] and rig.task(TASK).state is TaskState.READY
    report = health_report(store, config, rig.clock.now)["subscription"]
    assert not report["healthy"] and report["attention"][0]["kind"] == "key" and not key_file(store).exists()


def test_a_foreground_launch_fails_closed_on_a_missing_key(repo: Path, state_dir: Path, agent: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    cool(rig.coord.store, scope_of(rig.coord.store), T0 - 5000)
    key_file(rig.coord.store).unlink()
    rig.activate(TaskSpec("api", "backend", "API"))
    with pytest.raises(SubscriptionDeferredError, match="scope key"):
        rig.coord.run_task(TASK)
    assert sessions(agent) == 0 and not key_file(rig.coord.store).exists()


# -- Finding 3: component evidence in the operator's rebuild -----------------------------------------------------------

def test_the_rebuild_command_recovers_a_task_limit_with_its_original_identity_and_timing(
        store: StateStore, capsys: pytest.CaptureFixture[str]) -> None:
    scope = scope_of(store)
    entry = task_evidence(store, scope, T0, crash=True)                 # its events.jsonl line was lost
    corrupt(store)
    assert rebuild_cli(store, "--apply", "--quiescent") == 0
    assert "1 bound limit(s)" in capsys.readouterr().out
    [found] = load(store).scopes[scope]["observations"]
    assert {k: found[k] for k in ("id", "observed_epoch", "until_epoch", "reset_at", "reliable", "component")} == {
        k: entry[k] for k in ("id", "observed_epoch", "until_epoch", "reset_at", "reliable", "component")}
    assert found["recorded_by"] == "rebuild" and found["generation"] == 1


def test_the_rebuild_command_recovers_a_bound_runs_own_output_and_ends_its_probe(
        store: StateStore, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subscription_commands, "time", type("Clock", (), {"time": staticmethod(lambda: T0 + 60)}))
    scope = scope_of(store)
    cool(store, scope, T0 - 2000)                                        # until T0 - 1100: then the single probe
    holder = f"task:{TASK}:L1"
    assert admit(store, scope, holder, component="task", subject="t", now=T0 - 10, process=dead()).verdict == PROBE
    assert start_probe(store, scope, holder, now=T0 - 5, process=dead(), tags=[[RUN_TAG, "tag-00000001"]])
    bound_run(store)                                                    # its CLI reported the limit at T0, then died
    corrupt(store)                                                      # before the limit reached the record
    assert rebuild_cli(store, "--apply", "--quiescent") == 0 and "1 bound limit(s)" in capsys.readouterr().out
    rebuilt = load(store).scopes[scope]
    found = [o for o in rebuilt["observations"] if o["id"] == f"task:{TASK}:{TASK}.r1"]
    assert len(found) == 1 and (found[0]["observed_epoch"], found[0]["until_epoch"]) == (T0, RESET + 60)
    assert rebuilt["probe"] is None and rebuilt["history"][-1]["kind"] == "probe-released"  # ended by its own limit
    assert held(store, scope, now=T0 + 60).verdict == DEFER


def test_rebuild_evidence_is_only_what_is_bound_and_never_resurrects_a_cleared_limit(store: StateStore) -> None:
    scope = scope_of(store)
    task_evidence(store, scope, T0, crash=False)
    clear(store, scope, actor="operator (o)", reason="plan upgraded", now=T0 + 100, apply=True)
    bound_run(store, native_tag="tag-00000002")                          # another run's directory: never read
    with store.transaction():                                           # an unbound limit somewhere: never read
        store.append_event(TASK_EVIDENCE_EVENT, task=TASK, subscription_limit=limited().to_dict(), scope=None,
                           observation="task:x:y", observed_epoch=T0 + 150)
    found = run_evidence(store, store.events(), interval_seconds=900, now=T0 + 200)
    assert [(s, o["id"]) for s, o, _h in found] == [(scope, f"task:{TASK}:{TASK}.r1")]
    corrupt(store)
    result = rebuild(store, now=T0 + 200, apply=True, quiescent=True, reason="disk error",
                     evidence=lambda events: run_evidence(store, events, interval_seconds=900, now=T0 + 200))
    assert result["applied"] and result["evidence"] == 1
    assert held(store, scope, now=T0 + 300).verdict == PROBE            # the cleared limit stays settled


# -- Finding 4: concurrent and non-quiescent rebuilds ------------------------------------------------------------------

def test_a_stale_rebuild_never_overwrites_a_record_another_one_recovered(store: StateStore) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    corrupt(store)
    other, done = StateStore(store.root), []

    def meanwhile(_events: Any) -> list[Any]:                            # while the first one plans, unlocked
        if not done:
            done.append(rebuild(other, now=T0 + 5, apply=True, quiescent=True, reason="the other operator"))
        return []
    result = rebuild(store, now=T0 + 6, apply=True, quiescent=True, reason="first", evidence=meanwhile)
    assert done[0]["applied"] and not result["applied"] and "nothing to rebuild" in result["problem"]
    assert load(store).rebuilt_epoch == T0 + 5 and load(store).revision == 1
    assert [e["reason"] for e in store.events() if e["kind"] == "subscription-rebuilt"] == ["the other operator"]
    assert held(store, scope, now=T0 + 10).verdict == DEFER


def test_a_rebuild_waits_for_covered_runs_that_still_run(store: StateStore, tagged_sleeper: Any) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 2000)
    holder = f"task:{TASK}:L1"
    admit(store, scope, holder, component="task", subject="t", now=T0 - 10, process=dead())
    start_probe(store, scope, holder, now=T0 - 5, tags=[[RUN_TAG, "tag-00000009"]])  # its process: this one, alive
    corrupt(store)
    before = snapshot(store.root)
    dry = rebuild(store, now=T0)
    assert holder in dry["problem"] and dry["live"] == [holder] and "quiescent" in dry["problem"]
    assert not rebuild(store, now=T0, apply=True, quiescent=True, reason="disk error")["applied"]
    assert snapshot(store.root) == before
    tag = f"tag-live-{os.getpid()}"                                     # unique: tags are looked up host-wide
    with store.transaction():                                           # a bound run whose CLI still runs
        admitted_run(store, component="review", holder="review:f:a1", scope=scope, run="runs/r1",
                     tag=[RUN_TAG, tag], model=None, obs_id="review:f:r1", subject="r", process=dead())
    assert "review:f:a1" not in rebuild(store, now=T0)["live"]          # its launcher is gone, no CLI yet
    tagged_sleeper(tag)
    assert "review:f:a1" in rebuild(store, now=T0)["live"]              # its tagged CLI process lives
    with store.transaction():                                           # once settled, its processes do not matter
        admitted_settled(store, "review:f:a1", "runs/r1", "limit", by="run")
    assert "review:f:a1" not in rebuild(store, now=T0)["live"]


def test_a_rebuild_after_a_key_replacement_replays_nothing_of_the_old_key(store: StateStore) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    key_file(store).unlink()
    assert rebuild(store, now=T0 + 1, apply=True, quiescent=True, reason="key lost", new_key=True)["applied"]
    fresh = scope_of(store)
    corrupt(store)
    assert rebuild(store, now=T0 + 2, apply=True, quiescent=True, reason="disk error")["applied"]
    assert scope not in load(store).scopes and held(store, fresh, now=T0 + 3).verdict == PROBE


# -- clear: resolved under the lock, redacted output -------------------------------------------------------------------

def test_clear_resolves_its_scope_under_the_lock_and_prints_no_full_scope_id(
        store: StateStore, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    scope = scope_of(store)
    cool(store, scope, time.time(), reset=time.time() + 3600)
    depths: list[int] = []
    real = subscription_commands.load
    monkeypatch.setattr(subscription_commands, "load", lambda st: (depths.append(st._depth), real(st))[1])
    base = ["--state-dir", str(store.root), "worker", "subscription", "clear", redacted(scope), "--reason", "upgrade"]
    assert cli_main([*base, "--json"]) == 0 and cli_main([*base, "--apply", "--json"]) == 0
    assert depths == [0, 1]                                              # the applied one: under the coordinator lock
    out = capsys.readouterr().out
    assert scope not in out and scope[4:] not in out and redacted(scope) in out
    assert all("scope" not in json.loads(chunk) for chunk in out.replace("}\n{", "}\0{").split("\0"))


def test_a_scope_gone_before_the_lock_is_refused_without_a_write(store: StateStore,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    scope = scope_of(store)
    cool(store, scope, T0, reset=T0 + 3600)
    stale = load(store)
    key_file(store).unlink()
    assert rebuild(store, now=T0 + 1, apply=True, quiescent=True, reason="key lost",
                   new_key=True)["applied"]  # drops every scope
    real, calls = subscription_ledger.load, []
    monkeypatch.setattr(subscription_ledger, "load", lambda st: stale if not calls.append(1) and len(calls) == 1
                        else real(st))
    result = clear(store, scope, actor="operator (o)", reason="x", now=T0 + 2, apply=True)
    assert result["problem"] == "no such scope in the shared availability" and not result["applied"]
    assert not [e for e in store.events() if e["kind"] in ("subscription-clear-requested", "subscription-cleared")]
