"""Issue #104 (B3): Task Execution under the shared subscription availability.

The real Worker service, the real workflow and S1 launch gate, REAL native Claude Code runners running the fake
`claude` CLI (its `auth status` answers with the verified schema; a control file picks the account and scripts each
session: PR #97's limit envelope, a write, an unrelated failure), and the in-process mock runner for Codex. The
service's simulated clock drives the shared layer too (task_availability.CLOCK). No model, no subscription use.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest

from feature_coordinator import task_availability, workflow
from feature_coordinator.autonomy import SUBSCRIPTION, Outcome, classify, load_service
from feature_coordinator.cli import main as cli_main
from feature_coordinator.demo import build_coordinator
from feature_coordinator.model import TaskState
from feature_coordinator.native_backend import NativeCliRunner
from feature_coordinator.operations import build_runners
from feature_coordinator.runners import RunResult
from feature_coordinator.service import LAUNCH_TAG_ENV
from feature_coordinator.store import StateStore
from feature_coordinator.subscription_availability import (
    AVAILABLE, COOLING, PROBE_DUE, PROBING, observation, observation_id, view,
)
from feature_coordinator.subscription_ledger import admit, clear, load, observe, recover_probes, start_probe
from feature_coordinator.subscription_limit import SubscriptionLimit, iso
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.subscription_runs import ADMITTED_EVENT, SETTLED_EVENT
from feature_coordinator.subscription_runs import admitted as admitted_run
from feature_coordinator.subscription_ledger import scope_for
from feature_coordinator.subscription_scope import account_identity, directory
from feature_coordinator.task_availability import (
    DEFERRED_EVENT, SubscriptionDeferredError, foreground_deferral, launch_deferral, launch_settled, record_run, settle,
    settled_hook,
)
from feature_coordinator.task_budget import DEFERRAL, DEFERRED, PROGRESS, WORKSPACE, deferral_exemption_problem
from feature_coordinator.task_launch import begin_launch
from feature_coordinator.worker import FeatureWorker
from feature_coordinator.workflow import FeatureSpec, TaskSpec

from fc_helpers import config_with_agents, fake_broker_factory, install_fake_agent
from test_fc_autonomy import STEPS, T0, Rig, autonomous, long_waits, state_is
from test_fc_task_subscription import NOTICE, RESET, RETRY, TASK
from test_fc_worker_loop import ThreadHandle, thread_spawner

ACCOUNT_A: dict[str, Any] = {}   # the fake's default account
ACCOUNT_B = {"email": "other@example.invalid", "orgId": "11111111-0000-4000-8000-000000000000",
             "storedLoginOrganizationUuid": "11111111-0000-4000-8000-000000000000"}
DEFAULT_ACCOUNT = {"email": "not-a-real@example.invalid", "orgId": "00000000-0000-4000-8000-000000000000",
                   "storedLoginOrganizationUuid": "00000000-0000-4000-8000-000000000000"}
CMD = "w4.cmd"


def steer(agent: Path, *sequence: list, account: dict[str, Any] | None = None) -> None:
    Path(f"{agent}.json").write_text(json.dumps({"auth": "subscription", "account": account or {},
                                                 "sequence": list(sequence)}), encoding="utf-8")


def sessions(agent: Path) -> int:
    count = Path(f"{agent}.count")
    return int(count.read_text(encoding="utf-8")) if count.exists() else 0


def scope_of(store: StateStore, account: dict[str, Any] | None = None) -> str:
    status = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", **DEFAULT_ACCOUNT,
              **(account or {})}
    scope = scope_for(store, account_identity(status))
    assert scope is not None
    return scope


def cool(store: StateStore, scope: str, at: float, *, reset: float | None = None, name: str = "review-limit",
         component: str = "review") -> dict[str, Any]:
    """A trusted observation another component recorded (the shared layer's own write)."""
    limit = SubscriptionLimit(NOTICE, "five_hour", reset, "cli-epoch" if reset else "", ("result.api_error",))
    obs = observation(limit, at, interval_seconds=900, obs_id=observation_id(component, "elsewhere", name),
                      component=component, subject=f"{component} elsewhere", recorded_by="test")
    assert observe(store, scope, obs, now=at) == "recorded"
    return obs


def state(store: StateStore, scope: str, now: float) -> str:
    record = load(store)
    return view(record.scopes.get(scope), now, record.rebuilt_epoch).state


def shared_config(agent: Path, *, shared: bool = True, **worker: Any) -> Any:
    return config_with_agents(long_waits(subscription_shared=shared, **worker), agent)


class SharedRig(Rig):
    """The autonomy rig with REAL native Claude Code runners for *native* roles, the service's launch tag in the
    launch's environment (as a real launch process has it) and the shared layer on the rig's clock."""

    def __init__(self, repo: Path, state_dir: Path, *, config: Any, monkeypatch: pytest.MonkeyPatch,  # pylint: disable=too-many-arguments
                 native: tuple[str, ...] = ("backend",), before_launch: Any = None) -> None:
        super().__init__(repo, state_dir, config=config)
        for role in native:
            self.coord.runners[role] = NativeCliRunner(config.provider_for(role), config)  # type: ignore[arg-type]
        monkeypatch.setattr(task_availability, "CLOCK", self.clock)
        task_availability.forget_identities()
        self.launched: list[tuple[str, int, float]] = []
        self.before_launch = before_launch

    def spawn(self, task_id: str, launch: int, env: dict | None = None) -> ThreadHandle:
        self.launched.append((task_id, launch, self.clock.now))
        if self.before_launch:
            self.before_launch(task_id, launch)
        tag = (env or {}).get(LAUNCH_TAG_ENV, "")
        own = build_coordinator(self.coord.root, self.coord.store.root, config=self.config, gates=self.gates)
        own.runners = self.coord.runners

        def run() -> Any:
            os.environ[LAUNCH_TAG_ENV] = tag
            try:
                return own.run_task(task_id)
            finally:
                os.environ.pop(LAUNCH_TAG_ENV, None)
        return ThreadHandle(run)


@pytest.fixture
def agent(tmp_path: Path, fake_home: Path) -> Path:
    del fake_home
    return install_fake_agent(tmp_path / "agents")


def roles(config: Any, **models_or_providers: dict[str, str]) -> Any:
    found = dict(config.roles)
    for role, changes in models_or_providers.items():
        found[role] = dataclasses.replace(found[role], **changes)
    return dataclasses.replace(config, roles=found)


def write(path: str, text: str) -> list[dict[str, str]]:
    return [{"do": "write", "path": path, "text": text}]


API_WRITE, CMD_WRITE = write("backend/src/app.py", "ROUTES = ['/b3']\n"), write("cli/src/commands.py", "C = ['b3']\n")
LIMIT = [{"do": "limit", "epoch": int(RESET)}]


# -- 1. activation and compatibility -----------------------------------------------------------------------------------

def test_disabled_shared_availability_changes_nothing(repo: Path, state_dir: Path, agent: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, LIMIT, API_WRITE)
    rig = SharedRig(repo, state_dir, config=shared_config(agent, shared=False), monkeypatch=monkeypatch)
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=20).run()
    assert rig.task(TASK).state is TaskState.VERIFIED and rig.sched(TASK).exempt == [1] and sessions(agent) == 2
    assert not directory(state_dir).exists()                             # nothing read or written
    assert not [e for e in rig.events()
                if e["kind"].startswith("subscription-") and e["kind"] != "subscription-evidence"]


def test_only_native_claude_code_runners_are_covered(agent_config: Any) -> None:
    enabled = roles(agent_config, automation={"enabled": True})
    for backend, claude in (("native-cli", True), ("bwrap", False)):
        config = dataclasses.replace(enabled, runtime=dataclasses.replace(enabled.runtime, execution_backend=backend))
        runners = build_runners(config, {}, broker_factory=fake_broker_factory())
        covered = {role: task_availability.covered(runner) for role, runner in runners.items()}
        kinds = {role: config.provider_for(role).kind.value for role in runners}
        assert all(flag == (claude and kinds[role] == "claude-code") for role, flag in covered.items()), covered
        assert {"codex", "openai-compatible"} <= set(kinds.values())        # Codex and Qwen: never covered


def test_activation_works_with_native_cli_without_hardening(agent: Path) -> None:
    config = shared_config(agent)
    assert config.runtime.execution_backend == "native-cli" and not config.runtime.native_hardening.enabled
    assert task_availability.active(config) and not task_availability.active(shared_config(agent, shared=False))
    runner = NativeCliRunner(config.provider_for("backend"), config)  # type: ignore[arg-type]
    assert runner.shared_subscription and not runner.hardened         # the agents' permissions are unchanged


def test_the_repair_cap_and_local_budgets_are_refused_locally(repo: Path, state_dir: Path, agent: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    rig = SharedRig(repo, state_dir, config=shared_config(agent, max_launches_per_task=1), monkeypatch=monkeypatch)
    rig.activate(TaskSpec("api", "backend", "API"))
    task, rec = rig.task(TASK), rig.sched(TASK)
    assert not task_availability.local_refusal(rig.coord, task, rec, T0)
    rec.launches = 1                                                     # its ordinary budget is used up
    assert task_availability.local_refusal(rig.coord, task, rec, T0)
    rec.launches = 0
    monkeypatch.setattr(task_availability, "agent_attempt", lambda _s, _r: {"task": TASK, "launches": 2})
    assert task_availability.local_refusal(rig.coord, task, rec, T0)    # a due repair agent: its attempt's own cap
    monkeypatch.setattr(task_availability, "agent_attempt", lambda _s, _r: {"task": TASK, "launches": 0})
    assert task_availability.local_refusal(rig.coord, task, rec, T0) is not rig.config.github.repair.enabled


# -- 2. scheduling: the same account waits, others run ---------------------------------------------------------------

def test_a_limit_holds_another_task_of_the_same_account_until_one_probe_succeeds(  # pylint: disable=too-many-locals
        repo: Path, state_dir: Path, agent: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, LIMIT, API_WRITE, CMD_WRITE)
    config = roles(shared_config(agent), cli={"model": "sonnet"})          # another model, the same account
    rig = SharedRig(repo, state_dir, config=config, monkeypatch=monkeypatch, native=("backend", "cli"))
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("cmd", "cli", "Command"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    store, scope = rig.coord.store, scope_of(rig.coord.store)
    assert rig.launched == [(TASK, 1, T0)] and sessions(agent) == 1
    assert state(store, scope, T0 + 1) == COOLING and view(load(store).scopes[scope], T0).until == RETRY
    [observed] = rig.events("subscription-observed")
    assert observed["observation"]["recorded_by"] == "launch" and observed["scope"] == scope
    assert not [e for e in rig.events("worker-task-selected") if e["task"] == CMD]   # deferred before selection
    assert rig.coord.store.load_record("scheduling", CMD) is None          # no launch, charge, attempt or notice
    rig.service(until=state_is("AVAILABLE"), max_cycles=20).run()
    assert [(t, n) for t, n, _at in rig.launched] == [(TASK, 1), (TASK, 2), (CMD, 1)] and sessions(agent) == 3
    assert all(at >= RETRY for _t, _n, at in rig.launched[1:])
    api, cmd = rig.sched(TASK), rig.sched(CMD)
    assert (api.exempt, cmd.launches, cmd.exempt, cmd.attempts, cmd.subscription) == ([1], 1, [], {}, None)
    resolved = load(store).scopes[scope]["resolved"]
    assert resolved["holder"] == f"task:{TASK}:L2" and state(store, scope, rig.clock.now) == AVAILABLE
    [reserved] = rig.events("subscription-probe-reserved")                # by the write-ahead, with the launch tag
    assert reserved["probe"]["holder"] == f"task:{TASK}:L2" and reserved["probe"]["tags"][0][0] == LAUNCH_TAG_ENV
    [started_probe] = rig.events("subscription-probe-started")           # by the launch, with the CLI's run tag
    assert started_probe["holder"] == f"task:{TASK}:L2" and started_probe["started"]["tags"][0][0] == "FC_RUN_TAG"
    assert {e["model"] for e in rig.events("worker-agent-started")} == {config.model_for("backend"), "sonnet"}


def test_codex_and_another_account_remain_eligible(repo: Path, state_dir: Path, agent: Path, tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    other = install_fake_agent(tmp_path / "agents-b")
    steer(agent, API_WRITE)
    steer(other, CMD_WRITE, account=ACCOUNT_B)
    config = shared_config(agent)
    providers = {**config.providers, "claude_b": dataclasses.replace(config.providers["claude"], name="claude_b",
                                                                     executable=str(other))}
    config = roles(dataclasses.replace(config, providers=providers), cli={"provider": "claude_b"})
    rig = SharedRig(repo, state_dir, config=config, monkeypatch=monkeypatch, native=("backend", "cli"))
    store = rig.coord.store
    cool(store, scope_of(store), T0, reset=T0 + 7200)                    # account A is exhausted
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("cmd", "cli", "Command"),
                 TaskSpec("view", "frontend", "View"))
    rig.service(until=state_is("WAITING"), max_cycles=12).run()
    assert {t for t, _n, _at in rig.launched} == {CMD, "w4.view"}          # account B and Codex ran meanwhile
    assert rig.task(CMD).state is TaskState.VERIFIED and rig.task("w4.view").state is TaskState.VERIFIED
    assert sessions(agent) == 0 and sessions(other) == 1 and rig.task(TASK).state is TaskState.READY
    assert scope_of(store, ACCOUNT_B) not in load(store).scopes          # nothing recorded for account B


def test_foreground_launch_and_work_are_deferred(repo: Path, state_dir: Path, agent: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    config = shared_config(agent)
    coord = build_coordinator(repo, state_dir, config=config)
    coord.runners["backend"] = NativeCliRunner(config.provider_for("backend"), config)  # type: ignore[arg-type]
    feature = coord.activate(coord.plan(FeatureSpec("w4", "W4", (TaskSpec("api", "backend", "API"),))).id)
    import time as clock  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(task_availability, "CLOCK", clock.time)
    cool(coord.store, scope_of(coord.store), clock.time(), reset=clock.time() + 3600)
    with pytest.raises(SubscriptionDeferredError, match="no model request was made"):
        coord.run_task(TASK)
    assert sessions(agent) == 0 and coord.store.load_task(TASK).state is TaskState.READY
    [deferred] = [e for e in coord.store.events() if e["kind"] == DEFERRED_EVENT]
    assert deferred["holder"].startswith(f"task:{TASK}:fg:") and coord.store.load_record("scheduling", TASK) is None
    spawned, launches = thread_spawner(coord), []

    def bounded(task_id: str, attempt: int) -> Any:  # a busy loop fails here instead of hanging the suite
        launches.append(task_id)
        assert len(launches) <= 2, "relaunched a deferred task"
        return spawned(task_id, attempt)
    report = FeatureWorker(coord, bounded, poll_interval=0.02).run(feature.id)  # `work`
    assert sessions(agent) == 0 and coord.store.load_task(TASK).state is TaskState.READY and report is not None
    assert launches == [TASK]                                          # deferred once, not relaunched
    assert len([e for e in coord.store.events() if e["kind"] == DEFERRED_EVENT]) == 2


# -- 3. budgets: deferral before and after the write-ahead -----------------------------------------------------------

def test_a_deferral_before_the_write_ahead_spends_nothing(repo: Path, state_dir: Path, agent: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    rig = SharedRig(repo, state_dir, config=shared_config(agent, max_launches_per_task=1), monkeypatch=monkeypatch)
    store = rig.coord.store
    cool(store, scope_of(store), T0, reset=T0 + 7200)
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(max_cycles=1).run()                                      # one cycle: deferred, then it sleeps
    assert not rig.launched and sessions(agent) == 0 and store.load_record("scheduling", TASK) is None
    assert not rig.events("worker-task-selected") and not rig.events("worker-agent-started")
    record = [e for e in rig.events("worker-state") if e["state"] == "WAITING"][-1]
    assert "claude-code #" in record["reason"] and "no launch, charge or notice used" in record["reason"]
    assert rig.clock.sleeps[-1] == pytest.approx(7260)                   # until the reset plus margin, no busy loop
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()       # then: one probe, and it is done
    assert rig.launched == [(TASK, 1, T0 + 7260)] and rig.task(TASK).state is TaskState.VERIFIED


def test_the_definitive_gate_defers_before_anything_is_counted(repo: Path, state_dir: Path, agent: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    store = rig.coord.store
    rig.activate(TaskSpec("api", "backend", "API"))
    counted: list[str] = []
    monkeypatch.setattr("feature_coordinator.task_launch.count_launch",
                        lambda _store, task, _per: counted.append(task.id) or True)
    identity = account_identity({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                                 **DEFAULT_ACCOUNT})
    cool(store, scope_of(store), T0)
    head = rig.coord.git.rev_parse("refs/heads/feature/w4")
    assert begin_launch(rig.coord, rig.task(TASK), head, instance="a1b2c3d4e5f6", worker_id="w", per_attempt=2,
                        identity=identity, now=T0 + 10) is None
    assert not counted and store.load_record("scheduling", TASK) is None   # no repair launch, no launch identity
    assert rig.events("worker-subscription-deferred")[-1]["task"] == TASK
    launch = begin_launch(rig.coord, rig.task(TASK), head, instance="a1b2c3d4e5f6", worker_id="w", per_attempt=2,
                          identity=identity, now=T0 + 900)               # the cooldown is over: this is the probe
    assert launch == (1, "a1b2c3d4e5f6.1") and counted == [TASK]
    probe = load(store).scopes[scope_of(store)]["probe"]
    assert probe["holder"] == f"task:{TASK}:L1" and probe["tags"] == [[LAUNCH_TAG_ENV, "a1b2c3d4e5f6.1"]]


def test_a_late_deferral_after_the_write_ahead_is_exempt_and_settled_once(  # pylint: disable=too-many-locals
        repo: Path, state_dir: Path, agent: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    limits: list[int] = []

    def meanwhile(_task_id: str, launch: int) -> None:  # another component's limit after the write-ahead
        if launch == 1:
            limits.append(launch)
            cool(rig.coord.store, scope_of(rig.coord.store), rig.clock.now, reset=rig.clock.now + 3600)
    rig = SharedRig(repo, state_dir, config=shared_config(agent, max_launches_per_task=1), monkeypatch=monkeypatch,
                    before_launch=meanwhile)
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=8).run()
    rec = rig.sched(TASK)
    assert limits == [1] and sessions(agent) == 0                       # the agent never started
    assert (rec.launches, rec.exempt, rec.attempts, rec.subscription, rec.attention) == (1, [1], {}, None, None)
    assert rec.history[-1]["category"] == DEFERRED and rec.history[-1]["charge"] == "exempt"
    assert rig.task(TASK).state is TaskState.READY
    assert (load_service(rig.coord.store).last_error or {}).get("category") != DEFERRED   # not an error either
    before = rig.coord.store.load_record("scheduling", TASK)
    settle(rig.coord, TASK, Outcome(DEFERRED, "again"), 1, rig.clock.now)   # a repeated settlement changes nothing
    service = rig.service(max_cycles=1)
    service._apply(TASK, Outcome(DEFERRED, "again"), 1)
    assert rig.coord.store.load_record("scheduling", TASK) == before
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()      # max_launches_per_task 1: it may still run
    assert rig.task(TASK).state is TaskState.VERIFIED and rig.sched(TASK).launches == 2 and sessions(agent) == 1


def test_a_late_deferral_after_progress_keeps_its_charge(repo: Path, state_dir: Path, agent: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, write("backend/src/models.py", "M = 1\n"), write("backend/src/service.py", "S = 1\n"),
          write("backend/src/app.py", "A = 1\n"))
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    runner = rig.coord.runners["backend"]
    original = runner.run

    def run(request: Any) -> RunResult:
        result = original(request)
        if request.step == "models":   # after step 1 completed: another component's limit
            cool(rig.coord.store, scope_of(rig.coord.store), rig.clock.now, reset=rig.clock.now + 3600)
        return result
    runner.run = run  # type: ignore[method-assign]
    rig.activate(TaskSpec("api", "backend", "API", steps=STEPS))
    rig.service(until=state_is("WAITING"), max_cycles=8).run()
    rec = rig.sched(TASK)
    assert rec.history[-1]["category"] == DEFERRED
    assert rec.history[-1]["charge"].startswith("ordinary: it made progress")
    assert (rec.launches, rec.exempt, rec.attempts) == (1, [], {}) and sessions(agent) == 1
    rig.service(until=state_is("AVAILABLE"), max_cycles=12).run()
    assert rig.task(TASK).state is TaskState.VERIFIED and sessions(agent) == 3   # then steps 2 and 3, never 1 again


# -- 4. the probe: restart, success, failure -------------------------------------------------------------------------

def test_a_crash_during_probe_startup_releases_it_without_a_recovery(repo: Path, state_dir: Path, agent: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    store, scope = rig.coord.store, scope_of(rig.coord.store)
    cool(store, scope, T0 - 1000)                                        # expired: the next launch probes
    rig.activate(TaskSpec("api", "backend", "API"))
    identity = account_identity({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                                 **DEFAULT_ACCOUNT})
    head = rig.coord.git.rev_parse("refs/heads/feature/w4")
    assert begin_launch(rig.coord, rig.task(TASK), head, instance="deadbeef0001", worker_id="w", per_attempt=2,
                        identity=identity, now=T0) == (1, "deadbeef0001.1")  # ...the service died before the spawn
    assert state(store, scope, T0) == PROBING
    assert recover_probes(store, now=T0, settled=launch_settled(store))[0]["status"] == "active"  # still in flight
    rig.service(until=state_is("AVAILABLE"), max_cycles=12).run()       # a new service settles it, then probes again
    kinds = [(h["kind"], h.get("holder"), h.get("outcome")) for h in load(store).scopes[scope]["history"]]
    assert ("probe-released", f"task:{TASK}:L1", "inconclusive") in kinds
    assert load(store).scopes[scope]["resolved"]["holder"] == f"task:{TASK}:L2" and sessions(agent) == 1


def test_a_probe_reserved_for_a_launch_its_repair_attempt_refuses_is_released(
        repo: Path, state_dir: Path, agent: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    store, scope = rig.coord.store, scope_of(rig.coord.store)
    cool(store, scope, T0 - 1000)                                        # expired: the next launch probes
    rig.activate(TaskSpec("api", "backend", "API"))
    identity = account_identity({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                                 **DEFAULT_ACCOUNT})
    head = rig.coord.git.rev_parse("refs/heads/feature/w4")
    monkeypatch.setattr("feature_coordinator.task_launch.count_launch", lambda *_a: False)  # ended or used up meanwhile
    assert begin_launch(rig.coord, rig.task(TASK), head, instance="deadbeef0001", worker_id="w", per_attempt=2,
                        identity=identity, now=T0) is None
    assert state(store, scope, T0) == PROBE_DUE and store.load_record("scheduling", TASK) is None  # nothing counted
    released = [h for h in load(store).scopes[scope]["history"] if h["kind"] == "probe-released"]
    assert [h["holder"] for h in released] == [f"task:{TASK}:L1"]


def test_a_successful_probe_resolves_only_its_generation(repo: Path, state_dir: Path, agent: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE, CMD_WRITE)
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch, native=("backend", "cli"))
    store, scope = rig.coord.store, scope_of(rig.coord.store)
    cool(store, scope, T0 - 1000)
    runner = rig.coord.runners["backend"]
    original = runner.run

    def run(request: Any) -> RunResult:
        result = original(request)
        cool(store, scope, rig.clock.now, reset=rig.clock.now + 5000, name="newer")  # while the probe ran
        return result
    runner.run = run  # type: ignore[method-assign]
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("cmd", "cli", "Command", depends_on=("api",)))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    entry = load(store).scopes[scope]
    assert rig.task(TASK).state is TaskState.VERIFIED and entry["resolved"]["generation"] == 1
    assert state(store, scope, T0 + 100) == COOLING and rig.task(CMD).state is TaskState.READY  # the newer stays
    assert sessions(agent) == 1 and [t for t, _n, _at in rig.launched] == [TASK]


def test_a_failed_probe_never_recovers(repo: Path, state_dir: Path, agent: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, [{"do": "exit", "code": 3}])
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    store, scope = rig.coord.store, scope_of(rig.coord.store)
    cool(store, scope, T0 - 1000)
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    entry = load(store).scopes[scope]
    assert entry["resolved"] is None and entry["probe"] is None and state(store, scope, rig.clock.now) == PROBE_DUE
    assert entry["history"][-1]["outcome"] == "inconclusive"


@pytest.mark.parametrize("status", ["cancelled", "timeout", "rejected", "unavailable", "failed"])
def test_no_unrelated_run_end_is_a_recovery(store: StateStore, status: str, monkeypatch: pytest.MonkeyPatch,
                                            config: Any) -> None:
    monkeypatch.setattr(task_availability, "CLOCK", lambda: T0 + 1000)
    scope = scope_of(store)
    cool(store, scope, T0 - 1000)
    admit(store, scope, "task:t:L1", component="task", subject="t", now=T0)
    start_probe(store, scope, "task:t:L1", now=T0)
    task = build_task()
    record_run(store, config, task, RunResult("claude", status, error="x", details={}),
               {"subscription": {"scope": scope, "holder": "task:t:L1"}, "run_dir": "/x/run-1"})
    entry = load(store).scopes[scope]
    assert entry["probe"] is None and entry["resolved"] is None and view(entry, T0 + 1000).state == PROBE_DUE
    record_run(store, config, task, RunResult("claude", "completed", details={}),
               {"subscription": {"scope": scope, "holder": "task:t:L1"}, "run_dir": "/x/run-2"})
    assert load(store).scopes[scope]["resolved"] is None                # not the holder any more: never a recovery


def build_task() -> Any:
    from feature_coordinator.model import Task  # pylint: disable=import-outside-toplevel
    return Task(id="t", feature_id="f", role="backend", title="T")


# -- 5. evidence: trusted, local, unreadable, unverified -------------------------------------------------------------

def test_legacy_text_evidence_stays_local(repo: Path, state_dir: Path, agent: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    rig.coord.runners["frontend"].plan["w4.view"] = [RunResult("codex", "failed", error="runner exit 1: You've hit "
                                                                                       "your usage limit")]
    rig.activate(TaskSpec("view", "frontend", "View"), TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=12).run()
    assert rig.sched("w4.view").history[0]["category"] == SUBSCRIPTION  # a local wait only
    assert rig.task(TASK).state is TaskState.VERIFIED
    assert not rig.events("subscription-observed") and sessions(agent) == 1


def test_an_unreadable_record_fails_closed_for_claude_code_tasks_only(repo: Path, state_dir: Path, agent: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    store = rig.coord.store
    cool(store, scope_of(store), T0 - 5000)
    (directory(store.root) / "availability.json").write_text("{ torn", encoding="utf-8")
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("view", "frontend", "View"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    assert rig.task("w4.view").state is TaskState.VERIFIED and sessions(agent) == 0
    assert "unreadable" in rig.events("worker-state")[-2]["reason"] and rig.task(TASK).state is TaskState.READY


def test_an_unverified_identity_keeps_local_recovery_only(repo: Path, state_dir: Path, agent: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, LIMIT, LIMIT, account={"orgId": None})                # no organization: no verified identity
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch, native=("backend", "cli"))
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("cmd", "cli", "Command"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    assert sessions(agent) == 2 and {t for t, _n, _at in rig.launched} == {TASK, CMD}   # nothing shared
    assert rig.sched(TASK).waiting["category"] == SUBSCRIPTION and not directory(state_dir).exists()


# -- 6. local bounds, restarts and operator commands -----------------------------------------------------------------

def test_a_shared_cooldown_never_extends_a_local_recovery_deadline(repo: Path, state_dir: Path, agent: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, [{"do": "limit"}])                                    # no reset time: the 900 s recheck
    rig = SharedRig(repo, state_dir, config=shared_config(agent, subscription_max_wait_seconds=3600),
                    monkeypatch=monkeypatch)
    store = rig.coord.store
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(max_cycles=1).run()                                      # launch 1: the limit (its retry in 900 s)
    deadline = rig.sched(TASK).subscription["deadline_epoch"]
    assert deadline == T0 + 3600 and rig.clock.now == T0               # a cycle that launches does not idle
    cool(store, scope_of(store), T0 + 10, reset=T0 + 3 * 86400)          # another component: days of cooldown
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=12).run()
    rec = rig.sched(TASK)
    assert rec.attention["category"] == SUBSCRIPTION and "window ended" in rec.attention["reason"]
    assert rec.attention["since"] == iso(deadline + 1)                   # right after the local deadline, not days on
    assert rec.launches == 1 and sessions(agent) == 1


def test_restart_and_operator_resets_keep_the_shared_cooldown(repo: Path, state_dir: Path, agent: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    config = config_with_agents(autonomous(subscription_shared=True, idle_poll_seconds=60), agent)
    rig = SharedRig(repo, state_dir, config=config, monkeypatch=monkeypatch)
    store, scope = rig.coord.store, scope_of(rig.coord.store)
    cool(store, scope, T0, reset=T0 + 7200)
    rig.activate(TaskSpec("api", "backend", "API"))
    for _restart in range(3):
        rig.service(max_cycles=2).run()                                  # a restart: one cycle and a short idle
    assert cli_main(["--state-dir", str(state_dir), "worker", "reset-retries", TASK, "--apply"]) == 0
    assert state(store, scope, T0 + 10) == COOLING and not rig.launched and sessions(agent) == 0


# -- 7. units: binding and the exemption ------------------------------------------------------------------------------

def started(launch: int = 1, task: str = TASK) -> dict[str, Any]:
    return {"kind": "worker-agent-started", "task": task, "agent": "claude", "launch": launch, "structured": True}


def deferred(launch: int = 1, task: str = TASK, **changes: Any) -> dict[str, Any]:
    return {"kind": DEFERRED_EVENT, "task": task, "runner": "claude", "holder": f"task:{task}:L{launch}",
            "until": "x", "scope": "cc1-" + "a" * 24, "reason": "cooling", **changes}


def test_a_deferral_binds_only_to_its_own_launch() -> None:
    assert launch_deferral([started(1), deferred(1)], 1)["launch"] == 1
    assert launch_deferral([started(1), deferred(1), deferred(1)], 1) is None          # never guessed
    assert launch_deferral([started(1), deferred(1, holder=f"task:{TASK}:fg:abc")], 1) is None
    assert launch_deferral([started(1), deferred(1, runner="codex")], 1) is None
    assert launch_deferral([started(1), deferred(1), started(2)], 2) is None           # an earlier launch's
    assert launch_deferral([deferred(1)], 1) is None
    task = build_task()
    after = dataclasses.replace(task, id=TASK, state=TaskState.READY)
    assert classify(after, after, [started(1), deferred(1)], exit_code=1, launch=1).category == DEFERRED


def test_the_deferral_exemption_needs_a_bound_deferral_and_nothing_changed() -> None:
    from feature_coordinator.autonomy import Scheduling  # pylint: disable=import-outside-toplevel
    rec = Scheduling(id=TASK, feature_id="w4", launches=1, in_flight={"launch": 1, "baseline": {"repair": True}})
    good = Outcome(DEFERRED, "x", evidence={DEFERRAL: {"launch": 1}, PROGRESS: [], WORKSPACE: []})
    assert deferral_exemption_problem(rec, good, 1) == ""                # a repair launch too (its own cap stays)
    for evidence, why in (({DEFERRAL: {"launch": 2}, PROGRESS: [], WORKSPACE: []}, "no shared deferral"),
                          ({PROGRESS: [], WORKSPACE: []}, "no shared deferral"),
                          ({DEFERRAL: {"launch": 1}, PROGRESS: ["a commit"], WORKSPACE: []}, "made progress"),
                          ({DEFERRAL: {"launch": 1}, PROGRESS: [], WORKSPACE: ["changed"]}, "not verified"),
                          ({DEFERRAL: {"launch": 1}}, "could not be verified")):
        assert why in deferral_exemption_problem(rec, Outcome(DEFERRED, "x", evidence=evidence), 1)
    assert "not the launch in flight" in deferral_exemption_problem(
        dataclasses.replace(rec, in_flight=None), good, 1)
    assert "no baseline" in deferral_exemption_problem(dataclasses.replace(rec, in_flight={"launch": 1}), good, 1)


def test_a_settled_launch_never_releases_a_running_probe(store: StateStore, sleeper: Any) -> None:
    scope = scope_of(store)
    cool(store, scope, T0 - 1000)
    admit(store, scope, f"task:{TASK}:L1", component="task", subject="t", now=T0)
    _proc, identity = sleeper()
    start_probe(store, scope, f"task:{TASK}:L1", now=T0, process=identity)
    assert launch_settled(store)(load(store).scopes[scope]["probe"]) is True   # no scheduling record: settled
    assert recover_probes(store, now=T0 + 1, settled=launch_settled(store))[0]["status"] == "active"
    assert launch_settled(store)({"holder": "review:x:y"}) is None


@pytest.fixture
def sleeper() -> Any:
    import subprocess  # pylint: disable=import-outside-toplevel
    import sys  # pylint: disable=import-outside-toplevel
    started_procs: list[Any] = []

    def start() -> tuple[Any, dict[str, Any]]:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])  # pylint: disable=consider-using-with
        started_procs.append(proc)
        identity = ProcessIdentity.of_pid(proc.pid)
        assert identity is not None
        return proc, identity.to_dict()
    yield start
    for proc in started_procs:
        proc.kill()
        proc.wait()


def test_the_runs_own_verified_account_decides_at_the_launch_boundary(  # pylint: disable=too-many-locals
        repo: Path, state_dir: Path, agent: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A re-login between two runs of the SAME runner: the second run is judged by its own fresh check (account B),
    not by the first run's; a reservation it held for account A is released, never resolved."""
    steer(agent, API_WRITE)
    config = shared_config(agent)
    coord = build_coordinator(repo, state_dir, config=config)
    runner = NativeCliRunner(config.provider_for("backend"), config)  # type: ignore[arg-type]
    coord.runners["backend"] = runner
    coord.activate(coord.plan(FeatureSpec("w4", "W4", (TaskSpec("api", "backend", "API"),
                                                       TaskSpec("cmd", "backend", "Second")))).id)
    import time as clock  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(task_availability, "CLOCK", clock.time)
    assert coord.run_task(TASK).state is TaskState.VERIFIED and sessions(agent) == 1   # account A, available
    store, scope_a = coord.store, scope_of(coord.store)
    cool(store, scope_a, clock.time() - 2000)                            # expired: account A is due a probe...
    admit(store, scope_a, f"task:{CMD}:fg:x", component="task", subject="x", now=clock.time())  # held elsewhere
    cool(store, scope_a, clock.time(), reset=clock.time() + 3600, name="now")  # ...and now cooling
    steer(agent, write("backend/src/service.py", "S = 'b'\n"), account=ACCOUNT_B)  # the operator logged in as B
    assert coord.run_task(CMD).state is TaskState.VERIFIED and sessions(agent) == 2   # account B is not cooling
    assert scope_of(store, ACCOUNT_B) not in load(store).scopes or state(store, scope_of(store, ACCOUNT_B),
                                                                         clock.time()) == AVAILABLE
    assert state(store, scope_a, clock.time()) == COOLING


def test_a_foreground_launch_fails_closed_on_an_unreadable_record(repo: Path, state_dir: Path, agent: Path) -> None:
    steer(agent, API_WRITE)
    config = shared_config(agent)
    coord = build_coordinator(repo, state_dir, config=config)
    coord.runners["backend"] = NativeCliRunner(config.provider_for("backend"), config)  # type: ignore[arg-type]
    coord.activate(coord.plan(FeatureSpec("w4", "W4", (TaskSpec("api", "backend", "API"),))).id)
    cool(coord.store, scope_of(coord.store), T0 - 5000)
    (directory(state_dir) / "availability.json").write_text("{ torn", encoding="utf-8")
    with pytest.raises(SubscriptionDeferredError, match="unreadable"):
        coord.run_task(TASK)
    assert sessions(agent) == 0 and coord.store.load_task(TASK).state is TaskState.READY


def test_a_launch_on_another_subscription_releases_its_reservation(store: StateStore, monkeypatch: pytest.MonkeyPatch,
                                                                   config: Any) -> None:
    monkeypatch.setattr(task_availability, "CLOCK", lambda: T0)
    monkeypatch.setenv(LAUNCH_TAG_ENV, "a1b2c3d4e5f6.3")
    scope_a, scope_b = scope_of(store), scope_of(store, ACCOUNT_B)
    cool(store, scope_a, T0 - 2000)
    admit(store, scope_a, f"task:{TASK}:L3", component="task", subject="t", now=T0)   # reserved for account A
    identity_b = account_identity({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                                   **DEFAULT_ACCOUNT, **ACCOUNT_B})
    runner = type("Runner", (), {"shared_subscription": True, "name": "claude", "subscription": lambda self: type(
        "Check", (), {"ok": True, "identity": identity_b})()})()
    enabled = dataclasses.replace(config, worker=dataclasses.replace(config.worker, subscription_shared=True))
    execution: dict[str, Any] = {"id": "e1"}
    with store.transaction():
        task_availability.late_admission(store, enabled, build_task_named(TASK), runner, execution, "run-tag-1", "")
    bound = {k: execution["subscription"][k] for k in ("scope", "holder")}
    assert bound == {"scope": scope_b, "holder": f"task:{TASK}:L3"}
    entry = load(store).scopes[scope_a]
    assert entry["probe"] is None and entry["resolved"] is None          # released, never a recovery
    assert entry["history"][-1]["reason"] == "the run's verified account is another subscription"


def test_the_settlement_observes_what_the_launch_could_not_record(store: StateStore, config: Any) -> None:
    enabled = dataclasses.replace(config, worker=dataclasses.replace(config.worker, subscription_shared=True))
    coord = type("Coord", (), {"config": enabled, "store": store})()
    scope = scope_of(store)
    limit = SubscriptionLimit(NOTICE, "five_hour", T0 + 7200, "cli-epoch", ("result.api_error",))
    with store.transaction():
        store.append_event("worker-agent-started", task=TASK, agent="claude", launch=1, structured=True)
        store.append_event("subscription-evidence", task=TASK, runner="claude", status="failed", scope=scope,
                           observation=f"task:{TASK}:run-1", observed_epoch=T0, subscription_limit=limit.to_dict(),
                           unrecorded="LockBusyError: busy")
    settle(coord, TASK, Outcome(SUBSCRIPTION, "limit"), 1, T0 + 5)
    [obs] = load(store).scopes[scope]["observations"]
    assert (obs["id"], obs["recorded_by"], obs["until_epoch"]) == (f"task:{TASK}:run-1", "settlement", T0 + 7260)
    settle(coord, TASK, Outcome(SUBSCRIPTION, "limit"), 1, T0 + 6)       # again: a duplicate, nothing changes
    assert len(load(store).scopes[scope]["observations"]) == 1


def build_task_named(task_id: str) -> Any:
    from feature_coordinator.model import Task  # pylint: disable=import-outside-toplevel
    return Task(id=task_id, feature_id="w4", role="backend", title="T")


# -- B3 follow-up: a launch that died before recording its limit; foreground `work` -----------------------------------

def test_a_launch_that_died_before_recording_its_limit_is_reconciled_at_its_settlement(
        repo: Path, state_dir: Path, agent: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, LIMIT, API_WRITE)
    rig = SharedRig(repo, state_dir, config=shared_config(agent), monkeypatch=monkeypatch)
    store, scope = rig.coord.store, scope_of(rig.coord.store)
    died: list[str] = []

    def dies(*args: Any, **_kwargs: Any) -> Any:   # the launch process is killed right after its CLI exited
        died.append(args[3].status)
        stdout = Path(args[4]["run_dir"]) / "stdout.jsonl"
        os.utime(stdout, (rig.clock.now, rig.clock.now))               # the CLI wrote it at the simulated time
        raise RuntimeError("the launch process was killed")
    monkeypatch.setattr(workflow, "record_run", dies)
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=6).run()
    assert died == ["failed"] and sessions(agent) == 1                  # one model request, nothing recorded by it
    [obs] = load(store).scopes[scope]["observations"]
    [admitted] = [e for e in store.events() if e["kind"] == ADMITTED_EVENT]
    assert (obs["id"], obs["recorded_by"]) == (admitted["observation"], "recovery")
    assert admitted["holder"] == f"task:{TASK}:L1" and admitted["scope"] == scope and obs["until_epoch"] == RESET + 60
    assert rig.sched(TASK).history[-1]["category"] != SUBSCRIPTION     # the task's own outcome stays as classified
    settle(rig.coord, TASK, Outcome("interrupted", "again"), 1, rig.clock.now)  # settled again: nothing twice
    assert len(load(store).scopes[scope]["observations"]) == 1
    assert [e["recorded_by"] for e in store.events() if e["kind"] == SETTLED_EVENT] == ["recovery"]


def bound_run(store: StateStore, *, tag: str = "tag-00000001", native_tag: str = "tag-00000001",
              key_source: str = "none") -> str:
    """A run of launch 1 the launch process admitted and bound, whose CLI wrote PR #97's envelope at T0 (that launch
    process is gone: this PID, another start time)."""
    run = store.root / "runs" / f"{TASK}.r1"
    run.mkdir(parents=True)
    (run / "native.json").write_text(json.dumps({"run_tag": native_tag, "model": "CLI default"}), encoding="utf-8")
    info = {"status": "rejected", "resetsAt": int(RESET), "rateLimitType": "five_hour"}
    stream = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5", "apiKeySource": key_source},
              {"type": "rate_limit_event", "rate_limit_info": info},
              {"type": "result", "subtype": "success", "is_error": True, "result": NOTICE,
               "api_error_status": 429, "api_error": "usage_limit_reached"}]
    (run / "stdout.jsonl").write_text("".join(json.dumps(e) + "\n" for e in stream), encoding="utf-8")
    os.utime(run / "stdout.jsonl", (T0, T0))
    me = ProcessIdentity.current().to_dict()
    with store.transaction():
        scope = scope_of(store)
        store.append_event("worker-agent-started", task=TASK, agent="claude", launch=1, structured=True)
        admitted_run(store, component="task", holder=f"task:{TASK}:L1", scope=scope, run=f"runs/{TASK}.r1",
                     tag=["FC_RUN_TAG", tag], model=None, obs_id=f"task:{TASK}:{TASK}.r1", subject=TASK,
                     process={**me, "start_ticks": me["start_ticks"] + 1})
    return scope


@pytest.mark.parametrize(("outcome", "bound", "recovered"), [
    (Outcome("interrupted", "the launch died"), {}, True),
    (Outcome("unknown", "launch exit 1 without a recognized outcome"), {}, True),
    (Outcome("critical", "unexplained changes outside backend's paths"), {}, False),   # integrity first
    (Outcome("transient", "watchdog: the launch was hung"), {}, False),
    (Outcome("cancelled", "stopped by the operator"), {}, False),
    (Outcome("interrupted", "the launch died"), {"native_tag": "tag-00000002"}, False),  # another run's directory
    (Outcome("interrupted", "the launch died"), {"key_source": "ANTHROPIC_API_KEY"}, False),  # not the subscription
])
def test_reconciliation_reads_only_the_bound_runs_trusted_output(store: StateStore, config: Any, outcome: Outcome,
                                                                bound: dict[str, str], recovered: bool) -> None:
    enabled = dataclasses.replace(config, worker=dataclasses.replace(config.worker, subscription_shared=True))
    coord = type("Coord", (), {"config": enabled, "store": store})()
    scope = bound_run(store, **bound)
    settle(coord, TASK, outcome, 1, T0 + 30)
    found = load(store).scopes.get(scope, {}).get("observations") or []
    assert bool(found) is recovered
    if recovered:
        assert (found[0]["observed_epoch"], found[0]["until_epoch"], found[0]["recorded_by"]) == (T0, RESET + 60,
                                                                                                "recovery")


def test_a_foreground_work_launch_deferred_before_any_model_request_uses_no_attempt(
        repo: Path, state_dir: Path, agent: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steer(agent, API_WRITE)
    config = shared_config(agent)
    coord = build_coordinator(repo, state_dir, config=config)
    coord.runners["backend"] = NativeCliRunner(config.provider_for("backend"), config)  # type: ignore[arg-type]
    feature = coord.activate(coord.plan(FeatureSpec("w4", "W4", (TaskSpec("api", "backend", "API"),))).id)
    import time as clock  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(task_availability, "CLOCK", clock.time)
    cool(coord.store, scope_of(coord.store), clock.time(), reset=clock.time() + 3600)
    spawned = thread_spawner(coord)
    launches: list[str] = []

    def bounded(task_id: str, attempt: int) -> Any:  # a busy loop would relaunch the deferred task again and again
        launches.append(task_id)
        assert len(launches) <= 2, "relaunched a deferred task"
        return spawned(task_id, attempt)
    report = FeatureWorker(coord, bounded, max_attempts=1, poll_interval=0.02).run(feature.id)
    assert launches == [TASK] and "deferred by the shared subscription availability until" in report.deferred[TASK]
    assert not report.launches and TASK not in report.skipped and sessions(agent) == 0   # no busy loop, no failure
    assert coord.store.load_task(TASK).state is TaskState.READY and coord.store.load_record("scheduling", TASK) is None
    assert clear(coord.store, scope_of(coord.store), actor="operator", reason="test", now=clock.time(),
                 apply=True)["applied"]
    report = FeatureWorker(coord, thread_spawner(coord), max_attempts=1, poll_interval=0.02).run(feature.id)
    assert report.all_verified and len(report.launches) == 1 and sessions(agent) == 1 and not report.deferred


def test_a_foreground_deferral_after_a_model_request_keeps_the_attempt() -> None:
    fg = f"task:{TASK}:fg:abc"
    deferred = {"kind": DEFERRED_EVENT, "task": TASK, "holder": fg, "until": "2030-01-01T00:00:00Z", "reason": "r"}
    assert foreground_deferral([deferred], TASK) == {"until": "2030-01-01T00:00:00Z", "reason": "r"}
    assert foreground_deferral([{"kind": ADMITTED_EVENT, "holder": fg}, deferred], TASK) is None  # a step ran first
    assert foreground_deferral([{**deferred, "holder": f"task:{TASK}:L3"}], TASK) is None      # the service's
    assert foreground_deferral([{**deferred, "task": "w4.other", "holder": "task:w4.other:fg:x"}], TASK) is None


def test_the_workers_hook_releases_a_settled_task_launchs_probe_while_its_reserver_lives(store: StateStore) -> None:
    """recover_probes as the Worker calls it (settled_hook): a launch the service settled before its CLI started
    (a late deferral, a preflight refusal) leaves no probe behind while the service — its reserving process — lives."""
    from feature_coordinator.autonomy import Scheduling  # pylint: disable=import-outside-toplevel
    scope = scope_of(store)
    cool(store, scope, T0 - 1000)
    admit(store, scope, f"task:{TASK}:L1", component="task", subject="t", now=T0)   # this live process reserved it
    rec = Scheduling(id=TASK, feature_id="w4", launches=1, in_flight={"launch": 1})
    with store.transaction():
        store.save_record("scheduling", rec)
    assert recover_probes(store, now=T0 + 1, settled=settled_hook(store))[0]["status"] == "active"  # in flight
    with store.transaction():
        rec.in_flight = None                                             # the service settled launch 1
        store.save_record("scheduling", rec)
    found = recover_probes(store, now=T0 + 2, settled=settled_hook(store))
    assert [f["status"] for f in found] == ["abandoned"]
    assert load(store).scopes[scope]["probe"] is None   # released, never a success
    assert load(store).scopes[scope]["resolved"] is None
