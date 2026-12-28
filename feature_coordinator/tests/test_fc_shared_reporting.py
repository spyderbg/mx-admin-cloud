"""Issue #104 (B5): the Worker's reports of the shared subscription availability, and `subscription-smoke --apply` under
it.

The reports are read on real state: ledger states made by the ledger's own writes, deferrals made by the components'
real launch paths (the B4 rig: the real planner and reviewer with a scripted Claude Code, the real task runner on the
fake `claude` CLI), the commands' own output. The subscription smoke test runs its real launch processes on the fake
CLI. No model, no subscription use, no GitHub.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import argparse
import ast
import dataclasses
import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from feature_coordinator import (
    component_availability, planning_commands, review_commands, service_commands, subscription_commands,
    task_availability,
)
from feature_coordinator.cli import main as cli_main
from feature_coordinator.autonomy import iso, new_service_record
from feature_coordinator.service_commands import health_report
from feature_coordinator.config import default_config
from feature_coordinator.intake_poll import IntakePoller
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.issue_sync import SimulatedCrash
from feature_coordinator.model import FeatureState, TaskState
from feature_coordinator.native_backend import native_environment
from feature_coordinator.planning_subscription import WAITING_SHARED, WAITING_SUBSCRIPTION, planning_view
from feature_coordinator.review import ReviewRecord
from feature_coordinator.review_worker import review_view
from feature_coordinator.store import StateStore
from feature_coordinator.subscription_availability import COOLING, observation, observation_id
from feature_coordinator.errors import StateDirError
from feature_coordinator.subscription_deferrals import DEFERRALS_FLAG, current, deferrals, note_deferrals
from feature_coordinator.subscription_ledger import admit, clear, load, observe, pending_clears, start_probe
from feature_coordinator.subscription_limit import SubscriptionLimit
from feature_coordinator.subscription_report import shared_view
from feature_coordinator.subscription_scope import directory, redacted
from feature_coordinator.task_availability import SHARED_STATE_ENV, shared_store
from feature_coordinator.workflow import TaskSpec

from fc_helpers import child_env
from test_fc_autonomy import state_is
from test_fc_publish import github_origin, remote  # pylint: disable=unused-import
from test_fc_review import review_config
from test_fc_review_worker import Launcher
from test_fc_shared_components import (  # pylint: disable=unused-import
    CLI, PLAN_OK, B4Rig, b4, extend, extend_at, identity, limited, review_deferred, short_wait, task_limit, wlauncher,
    worker_rig,
)
from test_fc_task_shared_availability import (  # pylint: disable=unused-import
    ACCOUNT_B, API_WRITE, DEFAULT_ACCOUNT, SharedRig, agent, scope_of, sessions, shared_config, steer,
)
from test_fc_task_subscription import TASK
from test_fc_worker_loop import CLI as FC_CLI
from test_fc_worker_loop import write_config



def limit(reset: float | None) -> SubscriptionLimit:
    return SubscriptionLimit("You've hit your 5-hour limit", "five_hour", reset, "cli-epoch" if reset else "", ("x",))


def observed(store: StateStore, scope: str, at: float, *, reset: float | None = None, name: str = "1") -> None:
    observe(store, scope, observation(limit(reset), at, interval_seconds=900, obs_id=observation_id(
        "review", "f", name), component="review", subject="review pr7 attempt 1", recorded_by="run"), now=at)


def enabled(config: Any = None) -> Any:
    config = config or default_config()
    return dataclasses.replace(config, worker=dataclasses.replace(config.worker, subscription_shared=True))


def dead() -> dict[str, Any]:
    proc = subprocess.Popen(["sleep", "30"])  # pylint: disable=consider-using-with
    found = ProcessIdentity.of_pid(proc.pid)
    proc.kill()
    proc.wait()
    assert found is not None
    return found.to_dict()


def args(store: StateStore, **extra: Any) -> argparse.Namespace:
    return argparse.Namespace(state_dir=str(store.root), json=False, **extra)


def output(capsys: pytest.CaptureFixture[str], command: Any, *call: Any) -> tuple[int, str]:
    code = command(*call)
    return code, capsys.readouterr().out


def snapshot(root: Path) -> dict[str, tuple[str, int]]:
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file() and "locks" not in p.parts}


def live_service(store: StateStore, at: float) -> None:
    service = new_service_record()  # a live, responsive service (this process stands in for it)
    service.identity, service.state, service.heartbeat_at = ProcessIdentity.current().to_dict(), "WAITING", iso(at)
    with store.transaction():
        store.save_record("service", service)


# -- 1. every shared state, its meaning and its operator action ----------------------------------------------------

def scene(store: StateStore, kind: str, monkeypatch: pytest.MonkeyPatch) -> str:
    scope = scope_of(store)
    if kind == "cooling":
        observed(store, scope, time.time() - 60, reset=time.time() + 3600)
        return scope
    observed(store, scope, time.time() - 3600)                          # expired, unresolved: one probe is due
    if kind == "probe-due":
        return scope
    holder = {"probing": "planning:issue-1:plan-00000001", "probe-unsettled": "review:review-00aa",
              "probe-abandoned": "review:review-00bb", "probe-ownership-unknown": "task:w4.api:L3"}[kind]
    process = ProcessIdentity.current().to_dict() if kind in ("probing", "probe-ownership-unknown") else dead()
    admit(store, scope, holder, component=holder.split(":")[0], subject="the probe", now=time.time(), process=process)
    start_probe(store, scope, holder, now=time.time(), process=process)
    if kind == "probe-unsettled":                                       # the Worker has not collected its result yet
        with store.transaction():
            store.save_record("review", ReviewRecord.from_dict({
                "schema_version": 1, "id": "f", "issue_number": 1, "current": "k", "revision": 0, "updated_at": "x",
                "entries": [{"key": "k", "status": "running", "running": {"tag": "review-00aa"}}]}))
    if kind == "probe-ownership-unknown":                               # /proc cannot tell whether it is ours
        def unreadable(_self: Any) -> bool:
            raise ValueError("unreadable /proc entry")
        monkeypatch.setattr(ProcessIdentity, "is_alive", unreadable)
    return scope


@pytest.mark.parametrize(("kind", "next_launch", "healthy"), [
    ("cooling", "then the first covered launch probes", True),
    ("probe-due", "the next covered launch is the single probe", True),
    ("probing", "after the probe planning:issue-1:plan-00000001 settles", True),
    ("probe-unsettled", "after the probe review:review-00aa settles", True),
    ("probe-abandoned", "after the Worker releases the abandoned probe", True),
    ("probe-ownership-unknown", "after an operator clear", False)])
def test_every_shared_state_is_reported_with_its_meaning_and_action(store: StateStore, kind: str, next_launch: str,
                                                                     healthy: bool,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    scope = scene(store, kind, monkeypatch)
    shared = shared_view(store, enabled(review_config()), time.time())
    assert len(shared["scopes"]) == 1
    row = shared["scopes"][0]
    assert row["shown"] == redacted(scope) and row["kind"] == kind and next_launch in row["next_launch"]
    off = shared_view(store, enabled(), time.time())["scopes"][0]       # with the review off nobody collects its result
    assert off["kind"] == ("probe-abandoned" if kind == "probe-unsettled" else kind)
    assert shared["healthy"] is healthy and bool(shared["attention"]) is not healthy
    assert "reset-retries" not in row["action"]                         # a shared wait never resets a local budget
    assert ("subscription clear" in row["action"]) is (kind == "probe-ownership-unknown")  # only where nothing else can
    if kind == "cooling":
        assert row["remaining_seconds"] > 3000 and row["source"]["component"] == "review"
        assert row["source"]["reset_at"] and row["source"]["observed_at"] and row["source"]["subject"]
    if row["probe"]:
        assert row["probe"]["holder"] and row["probe"]["started"] and row["probe"]["status"] == kind


def test_an_unreadable_record_needs_an_operator_and_shows_nothing_as_available(store: StateStore) -> None:
    observed(store, scope_of(store), time.time() - 60, reset=time.time() + 3600)
    (directory(store.root) / "availability.json").write_text("{", encoding="utf-8")
    shared = shared_view(store, enabled(), time.time())
    assert not shared["readable"] and not shared["scopes"] and not shared["healthy"]
    assert len(shared["attention"]) == 1
    item = shared["attention"][0]
    assert item["kind"] == "unreadable" and "worker subscription rebuild" in item["action"]
    inactive = shared_view(store, default_config(), time.time())      # nothing is held back while inactive
    assert not inactive["readable"] and inactive["healthy"] and not inactive["attention"]


def test_disabled_shared_availability_reports_nothing(store: StateStore, capsys: pytest.CaptureFixture[str]) -> None:
    shared = shared_view(store, default_config(), time.time())
    assert (shared["active"], shared["scopes"], shared["deferred"], shared["healthy"]) == (False, [], [], True)
    assert health_report(store, default_config(), time.time())["subscription"]["active"] is False
    _code, out = output(capsys, service_commands.cmd_worker_status, args(store), default_config())
    assert "shared subscription" not in out
    _code, out = output(capsys, service_commands.cmd_worker_waiting, args(store), default_config())
    assert out.strip() == "nothing is waiting"
    assert not (store.root / "flags" / f"{DEFERRALS_FLAG}.json").exists() and not directory(store.root).exists()


# -- 2. the rebuild command: the action for an unreadable record --------------------------------------------------

def test_an_unreadable_record_is_rebuilt_only_by_an_operator(store: StateStore,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    observed(store, scope_of(store), time.time() - 60, reset=time.time() + 3600)
    path = directory(store.root) / "availability.json"
    base = ["--state-dir", str(store.root), "worker", "subscription", "rebuild", "--reason", "disk error"]
    assert cli_main(base) == 1 and "nothing to rebuild" in capsys.readouterr().out  # a readable record never is
    path.write_text("{", encoding="utf-8")
    before = snapshot(store.root)
    assert cli_main(base) == 0
    out = capsys.readouterr().out
    assert "dry run" in out and "COOLING after the rebuild" in out and snapshot(store.root) == before
    assert cli_main([*base, "--apply", "--quiescent"]) == 0
    kept = [p.read_text() for p in path.parent.glob("availability.json.aside-*")]
    assert "rebuilt" in capsys.readouterr().out and kept == ["{"]   # the unreadable original is kept
    assert load(store).rebuilt_epoch and shared_view(store, enabled(), time.time())["scopes"][0]["kind"] == "cooling"
    [event] = [e for e in store.events() if e["kind"] == "subscription-rebuilt"]
    assert event["reason"] == "disk error" and event["actor"].startswith("operator (")


# -- 3. fresh and local plan requests, reviews and tasks the shared availability defers -------------------------------

def test_a_fresh_plan_request_held_back_is_visible_and_never_answered(b4: B4Rig,
                                                                     capsys: pytest.CaptureFixture[str]) -> None:
    task_limit(b4)
    b4.now.at += 60
    number = b4.request_plan()
    b4.plan(CLI())
    [row] = [r for r in planning_view(b4.store) if r["issue"] == number]
    assert row["category"] == WAITING_SHARED and row["actor"] and row["request"] and row["attempts"] == 0
    assert b4.plan_record(number) is None                              # still unanswered: no record, no attempt
    assert row["shared"]["scope"] == redacted(b4.scope()) and row["shared"]["state"] == COOLING
    _code, out = output(capsys, planning_commands.cmd_status, args(b4.store), b4.config)
    assert f"#{number:<5} waiting-shared (no plan record yet)" in out and "WAITING_SHARED" in out
    _code, out = output(capsys, service_commands.cmd_worker_waiting, args(b4.store), b4.config)
    assert "Planning: WAITING_SHARED" in out and "no planner attempt used" in out
    assert "shared subscription " + redacted(b4.scope()) + ": COOLING" in out
    poller = IntakePoller(b4.coord, planner=b4.planner(CLI()), clock=b4.now)
    assert poller.poll(apply=False).service_state()[0] == "WAITING"   # a healthy wait for the Worker too
    b4.pub.tracker.unlabel_as(number, "worker:plan", "operator")
    b4.plan(CLI())                                                     # withdrawn: no longer shown as pending
    assert not [r for r in planning_view(b4.store) if r["issue"] == number]


def test_a_local_plan_wait_and_the_shared_hold_are_told_apart(b4: B4Rig,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    number = b4.request_plan()
    b4.plan(CLI(limited(b4.now() + 600)))                              # its own local wait (Issue #96)
    [row] = [r for r in planning_view(b4.store) if r["issue"] == number]
    assert row["category"] == WAITING_SUBSCRIPTION and row["shared"] is None  # the local wait holds it
    extend(b4, b4.now() + 7200)                                        # a longer shared cooldown meanwhile
    b4.now.at += 700                                                   # its own wait is over, the shared one is not
    b4.plan(CLI())
    [row] = [r for r in planning_view(b4.store) if r["issue"] == number]
    assert row["category"] == WAITING_SUBSCRIPTION and row["shared"]["state"] == COOLING
    assert row["shared"]["local"]["deadline"]                          # its own maximum wait stays visible
    _code, out = output(capsys, planning_commands.cmd_status, args(b4.store), b4.config)
    assert "WAITING_SUBSCRIPTION" in out and "shared: WAITING_SHARED" in out and "local recovery: its own wait" in out


def test_a_review_the_worker_holds_back_is_visible_before_its_first_entry(b4: B4Rig, wlauncher: Launcher,
                                                                         monkeypatch: pytest.MonkeyPatch,
                                                                         capsys: pytest.CaptureFixture[str]) -> None:
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    step = worker_rig(b4, wlauncher)
    extend_at(b4, time.time())
    step.poll()                                                        # held before any GitHub request or entry
    [row] = [r for r in review_view(b4.store) if r["feature"] == b4.feature]
    assert row["category"] == "waiting-shared" and row["entry"] is None and row["pr"] == b4.pr
    assert not wlauncher.calls
    _code, out = output(capsys, review_commands.cmd_status, args(b4.store), b4.config)
    assert "(no review entry yet)" in out and "deferred by the shared availability" in out
    _code, out = output(capsys, service_commands.cmd_worker_waiting, args(b4.store), b4.config)
    assert f"review {b4.feature}: waiting-shared — PR #{b4.pr} (no review entry yet)" in out
    assert "deferred by the shared availability" in out


def test_a_foreground_review_held_back_keeps_its_pending_entry_visible(b4: B4Rig,
                                                                     capsys: pytest.CaptureFixture[str]) -> None:
    extend(b4, b4.now() + 3600)
    review_deferred(b4)                                                # its entry exists, no attempt used
    [row] = [r for r in review_view(b4.store) if r["feature"] == b4.feature]
    assert row["category"] == "waiting-shared" and row["entry"] and row["attempts"] == 0
    _code, out = output(capsys, review_commands.cmd_status, args(b4.store), b4.config)
    assert "shared: review AI review of PR" in out


def test_a_task_held_back_waits_and_an_unrelated_provider_stays_eligible(repo: Path, state_dir: Path, agent: Path,
                                                                        monkeypatch: pytest.MonkeyPatch,
                                                                        capsys: pytest.CaptureFixture[str]) -> None:
    steer(agent, API_WRITE)
    config = shared_config(agent)
    rig = SharedRig(repo, state_dir, config=config, monkeypatch=monkeypatch, native=("backend",))
    store = rig.coord.store
    observed(store, scope_of(store), rig.clock.now, reset=rig.clock.now + 3600)
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("view", "frontend", "View"))
    rig.service(until=state_is("WAITING"), max_cycles=8).run()
    report = health_report(store, config, rig.clock.now)
    statuses = {t["task"]: t["status"] for t in report["tasks"]}
    assert statuses[TASK] == "waiting-shared" and statuses["w4.view"] == "verified"  # Codex ran meanwhile
    assert [t["task"] for t in report["waiting"]] == [TASK] and not report["attention"]
    _code, out = output(capsys, service_commands.cmd_worker_waiting, args(store), config)
    assert f"{TASK}: waiting-shared" in out and "no model request, nothing counted" in out
    assert sessions(agent) == 0 and rig.task(TASK).state is TaskState.READY


# -- 4. health, waiting and attention semantics -----------------------------------------------------------------------

def test_an_ordinary_shared_cooldown_is_a_healthy_wait(b4: B4Rig, capsys: pytest.CaptureFixture[str]) -> None:
    extend(b4, b4.now() + 3600)                                        # another component's limit
    b4.request_plan()
    b4.plan(CLI())
    live_service(b4.store, b4.now())
    report = health_report(b4.store, b4.config, b4.now())
    assert report["healthy"] is True and report["subscription"]["healthy"] and not report["attention"]
    code, out = output(capsys, service_commands.cmd_worker_attention, args(b4.store), b4.config)
    assert code == 0 and "nothing needs attention" in out
    code, out = output(capsys, service_commands.cmd_worker_health, args(b4.store), b4.config)
    assert code == 0 and f"shared subscription: {redacted(b4.scope())} cooling until" in out


def test_an_exhausted_local_wait_needs_an_operator_without_a_shared_reset(b4: B4Rig,
                                                                         capsys: pytest.CaptureFixture[str]) -> None:
    short_wait(b4, 3600)
    number = b4.request_plan()
    b4.plan(CLI(limited(b4.now() + 600)))
    extend(b4, b4.now() + 7260)
    b4.now.at += 3601
    b4.plan(CLI())                                                     # its own wait ended: operator attention
    live_service(b4.store, b4.now())
    report = health_report(b4.store, b4.config, b4.now())
    assert report["healthy"] is False and report["subscription"]["healthy"]  # the local budget, not the shared state
    code, out = output(capsys, service_commands.cmd_worker_attention, args(b4.store), b4.config)
    assert code == 1 and "SUBSCRIPTION_EXHAUSTED" in out and f"re-add `worker:plan` on #{number}" in out
    assert "worker subscription clear" not in out and "reset-retries" not in out


def test_an_unreadable_record_or_an_unattributable_probe_needs_an_operator(store: StateStore,
                                                                           monkeypatch: pytest.MonkeyPatch,
                                                                           capsys: pytest.CaptureFixture[str]) -> None:
    config = enabled()
    scene(store, "probe-ownership-unknown", monkeypatch)
    code, out = output(capsys, service_commands.cmd_worker_attention, args(store), config)
    assert code == 1 and "cannot be attributed to a process" in out and "worker subscription clear" in out
    monkeypatch.undo()
    (directory(store.root) / "availability.json").write_text("[]", encoding="utf-8")
    code, out = output(capsys, service_commands.cmd_worker_attention, args(store), config)
    assert code == 1 and "unreadable" in out and "worker subscription rebuild" in out
    live_service(store, time.time())                                   # a live, responsive service: only the record
    assert health_report(store, config, time.time())["healthy"] is False  # makes the Worker unhealthy
    assert health_report(store, default_config(), time.time())["healthy"] is True  # inactive: it holds nothing back


# -- 5. read-only and redacted ----------------------------------------------------------------------------------------

def test_the_reports_are_read_only_and_redacted(b4: B4Rig, capsys: pytest.CaptureFixture[str]) -> None:
    task_limit(b4)
    review_deferred(b4)
    b4.request_plan()
    b4.plan(CLI())
    store, config = b4.store, b4.config
    before = snapshot(store.root)
    texts = [json.dumps(shared_view(store, config, b4.now())),
             json.dumps(health_report(store, config, b4.now()), default=str)]
    for command, extra in ((service_commands.cmd_worker_status, {}), (service_commands.cmd_worker_waiting, {}),
                           (service_commands.cmd_worker_attention, {}), (service_commands.cmd_worker_health, {}),
                           (subscription_commands.cmd_status, {}), (planning_commands.cmd_status, {}),
                           (review_commands.cmd_status, {})):
        for as_json in (False, True):
            command(argparse.Namespace(state_dir=str(store.root), json=as_json, **extra), config)
            texts.append(capsys.readouterr().out)
    assert snapshot(store.root) == before                              # nothing created, nothing written
    key = (directory(store.root) / "scope.key").read_bytes()
    secrets = [DEFAULT_ACCOUNT["email"], DEFAULT_ACCOUNT["orgId"], identity(), b4.scope(), key.hex()]
    assert not [s for s in secrets for text in texts if s in text]
    assert any(redacted(b4.scope()) in text for text in texts)


# -- 6. subscription-smoke --apply under the shared availability ----------------------------------------------------

def smoke_config(tmp_path: Path, agent_path: Path, *, shared: bool = True) -> Path:
    path = write_config(tmp_path / "config.yaml", agent_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["worker"].setdefault("retry", {}).setdefault("subscription", {})["shared"] = shared
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def smoke(tmp_path: Path, config: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*FC_CLI, "--state-dir", str(tmp_path / "state"), "--project-config", str(config),
                           "subscription-smoke", "--workdir", str(tmp_path / "smoke"), *extra], capture_output=True,
                          text=True, env=child_env(), cwd=tmp_path, timeout=300, check=False)


def smoke_plan(stdout: str) -> dict[str, Any]:
    return json.loads(stdout[:stdout.index("\n}\n") + 2])


@pytest.fixture
def main_state(tmp_path: Path) -> StateStore:
    from feature_coordinator.statedir import ensure_state_dir  # pylint: disable=import-outside-toplevel
    return StateStore(ensure_state_dir(tmp_path / "state"))


def test_subscription_smoke_never_bypasses_an_active_shared_cooldown(tmp_path: Path, fake_home: Path, agent: Path,
                                                                     main_state: StateStore) -> None:
    del fake_home
    Path(f"{agent}.json").write_text(json.dumps({"follow_prompt": True}), encoding="utf-8")
    config = smoke_config(tmp_path, agent)
    observed(main_state, scope_of(main_state), time.time(), reset=time.time() + 3600)
    before = snapshot(main_state.root)
    dry = smoke(tmp_path, config)
    shared = smoke_plan(dry.stdout)["shared_availability"]
    assert dry.returncode == 1 and shared["verdict"] == "defer" and shared["state"] == COOLING, dry.stdout + dry.stderr
    assert "BLOCKER: shared subscription availability" in dry.stdout and snapshot(main_state.root) == before
    run = smoke(tmp_path, config, "--apply")
    assert run.returncode == 1 and "no model request is made" in run.stdout, run.stdout + run.stderr
    assert not (tmp_path / "smoke").exists() and sessions(agent) == 0 and snapshot(main_state.root) == before


def test_subscription_smoke_respects_a_probe_in_progress(tmp_path: Path, fake_home: Path, agent: Path,
                                                         main_state: StateStore) -> None:
    del fake_home
    config = smoke_config(tmp_path, agent)
    scope = scope_of(main_state)
    observed(main_state, scope, time.time() - 3600)
    me = ProcessIdentity.current().to_dict()
    admit(main_state, scope, "planning:issue-9:plan-00000009", component="planning", subject="p", now=time.time(),
          process=me)
    start_probe(main_state, scope, "planning:issue-9:plan-00000009", now=time.time(), process=me)
    dry = smoke(tmp_path, config)
    shared = smoke_plan(dry.stdout)["shared_availability"]
    assert dry.returncode == 1 and shared["verdict"] == "defer" and "probe" in shared["reason"], dry.stdout


def test_subscription_smoke_on_another_account_or_disabled_is_unaffected(tmp_path: Path, fake_home: Path,
                                                                        agent: Path, main_state: StateStore) -> None:
    del fake_home
    observed(main_state, scope_of(main_state, ACCOUNT_B), time.time(), reset=time.time() + 3600)  # B is cooling
    dry = smoke(tmp_path, smoke_config(tmp_path, agent))              # the fake CLI is logged in as A
    assert dry.returncode == 0 and smoke_plan(dry.stdout)["shared_availability"]["verdict"] == "allow", dry.stdout
    before = snapshot(main_state.root)
    dry = smoke(tmp_path, smoke_config(tmp_path, agent, shared=False))
    shared = smoke_plan(dry.stdout)["shared_availability"]
    assert dry.returncode == 0 and shared["active"] is False and snapshot(main_state.root) == before


def test_subscription_smoke_may_be_the_single_probe_and_records_its_success(tmp_path: Path, fake_home: Path,
                                                                           agent: Path,
                                                                           main_state: StateStore) -> None:
    del fake_home
    Path(f"{agent}.json").write_text(json.dumps({"follow_prompt": True}), encoding="utf-8")
    config = smoke_config(tmp_path, agent)
    scope = scope_of(main_state)
    observed(main_state, scope, time.time() - 3600)                   # the cooldown is over: one probe is due
    dry = smoke(tmp_path, config)
    assert smoke_plan(dry.stdout)["shared_availability"]["verdict"] == "probe", dry.stdout
    run = smoke(tmp_path, config, "--apply")
    assert run.returncode == 0 and "subscription smoke test: PASSED" in run.stdout, run.stdout + run.stderr
    scoped = load(main_state).scopes[scope]
    assert scoped["resolved"]["holder"].startswith("task:subscription-smoke.backend:fg:")  # its first Claude Code run
    assert shared_view(main_state, enabled(), time.time())["scopes"][0]["kind"] == "available"
    kinds = [e["kind"] for e in main_state.events() if e["kind"].startswith("subscription-probe")]
    assert kinds[:2] == ["subscription-probe-reserved", "subscription-probe-started"]
    outputs = [p.read_text(encoding="utf-8") for p in tmp_path.rglob("stdout.jsonl")]  # each agent's environment
    assert len([t for t in outputs if "env_keys" in t]) == 3 and not [t for t in outputs if SHARED_STATE_ENV in t]


# -- 7. the deferral notes themselves --------------------------------------------------------------------------------

def entry(component: str, **extra: Any) -> dict[str, Any]:
    return {"component": component, "subject": f"a {component} launch", "scope": "", "state": COOLING,
            "until": None, "reason": "r", "since": "2026-12-06T00:00:00Z", **extra}


def test_deferral_notes_change_only_when_their_set_changes(store: StateStore) -> None:
    flag = store.root / "flags" / f"{DEFERRALS_FLAG}.json"
    note_deferrals(store, "planning", {})                              # nothing recorded, nothing to record
    assert not flag.exists()
    note_deferrals(store, "planning", {"planning:#1": entry("planning", issue=1)})
    note_deferrals(store, "review", {"review:f": entry("review", feature="f")})
    written = flag.stat().st_mtime_ns
    time.sleep(0.01)
    note_deferrals(store, "planning", {"planning:#1": {**entry("planning", issue=1), "since": "later"}})
    assert flag.stat().st_mtime_ns == written                          # unchanged: a waiting Worker writes nothing
    assert deferrals(store)["planning:#1"]["since"] == "2026-12-06T00:00:00Z"  # first seen, kept
    note_deferrals(store, "review", {}, keys=["review:g"])             # a run of another feature: f stays
    assert set(deferrals(store)) == {"planning:#1", "review:f"}
    note_deferrals(store, "review", {"review:g": entry("review", feature="g")}, keys=["review:g"])  # g only: f stays
    assert set(deferrals(store)) == {"planning:#1", "review:f", "review:g"}
    note_deferrals(store, "review", {}, keys=["review:f", "review:g"])
    note_deferrals(store, "planning", {})
    assert deferrals(store) == {}


def test_the_view_keeps_only_deferrals_that_still_hold_something_back(store: StateStore) -> None:
    scope = scope_of(store)
    observed(store, scope, time.time() - 60, reset=time.time() + 3600)
    other = scope_of(store, ACCOUNT_B)
    observed(store, other, time.time() - 7200)
    note_deferrals(store, "planning", {"planning:#1": entry("planning", issue=1, scope=redacted(scope)),
                                       "planning:#2": entry("planning", issue=2, scope="claude-code #00000000")})
    note_deferrals(store, "task", {"task:w4.gone": entry("task", task="w4.gone", scope=redacted(scope))})
    note_deferrals(store, "review", {"review:f": entry("review", feature="f", scope=redacted(scope))})
    shown = shared_view(store, enabled(), time.time())
    assert [e.get("issue") for e in shown["deferred"]] == [1]         # an unknown task / feature, an available scope
    assert not shared_view(store, default_config(), time.time())["deferred"]  # inactive: nothing held back


def test_a_smoke_launch_admits_only_against_a_real_coordinator_state(store: StateStore, tmp_path: Path) -> None:
    assert shared_store(store, {}) is store
    assert shared_store(store, {SHARED_STATE_ENV: str(store.root)}).root == store.root
    for named in ("relative/state", str(tmp_path / "missing")):
        with pytest.raises(StateDirError, match="names no coordinator state directory"):
            shared_store(store, {SHARED_STATE_ENV: named})


# -- 8. B6: the final safety checks -----------------------------------------------------------------------------------

def test_a_redacted_scope_clears_exactly_one_scope_resolved_before_anything_is_written(
        store: StateStore, capsys: pytest.CaptureFixture[str]) -> None:
    twin_a, twin_b, other = (f"cc1-aaaaaaaa{'1' * 16}", f"cc1-aaaaaaaa{'2' * 16}", f"cc1-bbbbbbbb{'3' * 16}")
    for scope in (twin_a, twin_b, other):                              # two scopes share their shown form
        observed(store, scope, time.time(), reset=time.time() + 3600)
    with pytest.raises(SimulatedCrash):                                # an operator's recorded, unapplied clear
        clear(store, twin_b, actor="operator (o)", reason="recorded first", now=time.time(), apply=True,
              faults={"crash-after-clear-intent"})
    assert pending_clears(store, load(store))
    base = ["--state-dir", str(store.root), "worker", "subscription", "clear"]
    before = snapshot(store.root)
    for wanted in ("#aaaaaaaa", "claude-code #aaaaaaaa", "aaaa", "#bbbb", "bbbbbbb", "#cccccccc", "cc1-aaaaaaaa",
                   "11111111", "33333333", "*", ""):  # ambiguous, too short (even if unique), unknown, not a prefix
        assert cli_main([*base, wanted, "--reason", "x", "--apply"]) == 1, wanted
        assert snapshot(store.root) == before, wanted                  # refused before anything is written
    assert "more than one scope" in capsys.readouterr().err
    assert cli_main([*base, "aaaaaaaa1111", "--reason", "plan upgraded"]) == 0  # a dry run writes nothing either
    assert snapshot(store.root) == before
    assert cli_main([*base, "#aaaaaaaa1111", "--reason", "plan upgraded", "--apply"]) == 0
    scopes = load(store).scopes
    assert scopes[twin_a]["cleared"]["reason"] == "plan upgraded"     # the one scope it names
    assert scopes[twin_b]["cleared"]["reason"] == "recorded first"    # the recorded decision, exactly as recorded
    assert scopes[other]["cleared"] is None and not pending_clears(store, load(store))
    assert [e["scope"] for e in store.events() if e["kind"] == "subscription-cleared"] == [twin_b, twin_a]


def test_a_smoke_launch_refuses_an_unsafe_shared_state(store: StateStore, tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(store.root)
    with pytest.raises(StateDirError, match="a symlink"):
        shared_store(store, {SHARED_STATE_ENV: str(link)})
    store.root.chmod(0o770)
    try:
        with pytest.raises(StateDirError, match="group/other writable"):
            shared_store(store, {SHARED_STATE_ENV: str(store.root)})
    finally:
        store.root.chmod(0o700)
    assert shared_store(store, {SHARED_STATE_ENV: str(store.root)}).root == store.root


def test_the_shared_state_variable_never_reaches_an_agent(tmp_path: Path) -> None:
    env = native_environment(source={"PATH": "/usr/bin", "HOME": str(tmp_path), SHARED_STATE_ENV: str(tmp_path)})
    assert SHARED_STATE_ENV not in env and env["HOME"] == str(tmp_path)


def test_stale_deferral_notes_never_outlive_the_ledger_or_the_component(b4: B4Rig, wlauncher: Launcher,
                                                                       monkeypatch: pytest.MonkeyPatch,
                                                                       capsys: pytest.CaptureFixture[str]) -> None:
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    extend(b4, b4.now() + 3600)                                        # in force on the rig's clock (planning)
    extend_at(b4, time.time())                                         # and on the real clock (the Worker step)
    number = b4.request_plan()
    b4.plan(CLI())
    worker_rig(b4, wlauncher).poll()
    assert [r["category"] for r in planning_view(b4.store) if r["issue"] == number] == [WAITING_SHARED]
    assert [r["category"] for r in review_view(b4.store) if r["feature"] == b4.feature] == [WAITING_SHARED]
    b4._park(b4.feature, FeatureState.BLOCKED)                       # the feature left review since
    assert not [r for r in review_view(b4.store) if r["feature"] == b4.feature]
    _code, out = output(capsys, review_commands.cmd_status, args(b4.store), b4.config)
    assert "(no review entry yet)" not in out
    b4._park(b4.feature, FeatureState.REVIEW)
    clear(b4.store, b4.scope(), actor="operator (o)", reason="plan upgraded", now=time.time(), apply=True)
    assert {e["component"] for e in deferrals(b4.store).values()} == {"planning", "review"}  # still recorded
    assert not [r for r in planning_view(b4.store) if r["issue"] == number]   # but no longer backed by the ledger
    assert not [r for r in review_view(b4.store) if r["feature"] == b4.feature]
    _code, out = output(capsys, planning_commands.cmd_status, args(b4.store), b4.config)
    assert "waiting-shared" not in out
    _code, out = output(capsys, review_commands.cmd_status, args(b4.store), b4.config)
    assert "waiting-shared" not in out
    assert not shared_view(b4.store, b4.config, time.time())["deferred"]


def test_deferral_notes_never_authorize_a_launch_or_hold_one_back(b4: B4Rig) -> None:
    extend(b4, b4.now() + 3600)
    number = b4.request_plan()
    b4.plan(CLI())                                                     # held back, noted
    note_deferrals(b4.store, "planning", {})                           # the note removed: nothing is authorized
    cli = CLI()
    b4.plan(cli)
    assert cli.requests == 0 and b4.plan_record(number) is None
    clear(b4.store, b4.scope(), actor="operator (o)", reason="plan upgraded", now=b4.now(), apply=True)
    note_deferrals(b4.store, "planning", {f"planning:#{number}": {  # a forged note: it holds nothing back
        "component": "planning", "issue": number, "scope": redacted(b4.scope()), "state": COOLING, "until": None,
        "reason": "forged", "since": "2026-12-06T00:00:00Z"}})
    cli = CLI(PLAN_OK)
    b4.plan(cli)
    record = b4.plan_record(number)
    assert cli.requests == 1 and record is not None and record.status == "published"  # it ran, as without a note
    assert not [e for e in deferrals(b4.store).values() if e.get("issue") == number]  # and the note is replaced


READERS = {("subscription_report", "shared_view"), ("planning_subscription", "planning_view"),
           ("review_worker", "review_view"), ("planning_commands", "cmd_status"), ("review_commands", "cmd_status"),
           ("subscription_deferrals", "note_deferrals"), ("subscription_deferrals", "current")}


def _imports(tree: ast.AST) -> set[str]:
    return {str(n.module).rsplit(".", 1)[-1] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
            and any(a.name == "current" for a in n.names)}


def test_only_the_reports_read_the_deferral_notes() -> None:
    """The notes are reporting metadata: no admission, budget or availability decision reads them."""
    found = set()
    for path in sorted(Path(component_availability.__file__).parent.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for call in (n for n in ast.walk(func) if isinstance(n, ast.Call)):
                name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
                if name == "deferrals" or (name == "current" and "subscription_deferrals" in _imports(tree)):
                    found.add((path.stem, func.name))
    assert found <= READERS, found - READERS
    assert ("subscription_report", "shared_view") in found


def test_recorded_deferrals_follow_the_ledger_and_stay_visible_when_it_is_unreadable(store: StateStore) -> None:
    scope = scope_of(store)
    observed(store, scope, time.time(), reset=time.time() + 3600)
    note_deferrals(store, "planning", {"planning:#1": entry("planning", issue=1, scope=redacted(scope))})
    note_deferrals(store, "review", {"review:f": entry("review", feature="f", scope=redacted(scope))})
    assert set(current(store, "planning", time.time())) == {"planning:#1"}  # one component's own only
    assert set(current(store, "planning", time.time() + 7200)) == {"planning:#1"}  # probe due: still not available
    clear(store, scope, actor="operator (o)", reason="plan upgraded", now=time.time(), apply=True)
    assert not current(store, "planning", time.time())                 # available again: nothing backs it
    (directory(store.root) / "availability.json").write_text("{", encoding="utf-8")
    assert set(current(store, "planning", time.time())) == {"planning:#1"}  # unreadable: fail closed, still shown
