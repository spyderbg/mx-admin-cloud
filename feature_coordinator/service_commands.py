"""W4 operator commands: `python -m feature_coordinator worker …` (the autonomous Worker service, service.py).

    worker start [--max-cycles N] [--exit-when-idle]   run the service in the foreground (systemd runs this)
    worker status                                       one screen: state, current agent, waits, attention
    worker health [--json]                              structured health; exit 1 unless healthy
    worker waiting / worker attention                   what waits (retry, subscription; Issue #104: the shared
                                                        subscription availability) / what needs an operator
    worker pause [--reason R] / worker resume           stop / restart scheduling new work (an active agent finishes)
    worker stop [--after-current]                       graceful stop (cancel the active agent; checkpoints stay)
                                                        or after the active task has finished
    worker reset-retries TASK [--apply]                 an operator decision: clear a task's retry budgets and attention
                                                        (Issue #102: and its subscription recovery window; the launch
                                                        identity goes on, launch numbers are never reused)
    worker systemd-unit [--config FILE]                 print the systemd --user unit (nothing is installed);
                                                        --config defaults to the global --project-config, and
                                                        an explicit global --state-dir / --tracker is kept in ExecStart

Status, health, waiting and attention are READ-ONLY: they never create state, start work or ask
a model. Control commands record the request and signal only the recorded service process, after
re-verifying its identity (pid + start time + boot id).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Any

from .autonomy import (
    NEEDS_ATTENTION,
    OFFLINE,
    OPERATOR_ACTIONS,
    SUBSCRIPTION,
    Scheduling,
    UNRESPONSIVE,
    blocking_survivors,
    claim_view,
    diagnose,
    epoch,
    iso,
    load_scheduling,
    load_service,
    read_control,
    safe_identity,
    task_status,
    write_control,
)
from .config import ProjectConfig
from .errors import ConfigError, CoordinatorError
from .locks import ProcessIdentity
from .model import TaskState, transition_task
from .statedir import ensure_state_dir, resolve_state_dir
from .store import StateStore
from .subscription_report import deferral_line, summary, view_lines
from .task_budget import budget_line, budget_view, operator_reset

UNIT_TEMPLATE = Path(__file__).resolve().parent / "systemd" / "mx-admin-worker.service.in"
REPO_ROOT = Path(__file__).resolve().parents[1]
UNIT_EXECUTABLES = ("claude", "codex", "gh")  # the agent CLIs and the GitHub CLI (intake, publishing)
UNIT_SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin")


def _print(text: str = "") -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _state_path(args: argparse.Namespace, config: ProjectConfig) -> Path:
    return Path(args.state_dir) if args.state_dir else resolve_state_dir(app_dir=config.state_app_dir)


def _readonly_store(args: argparse.Namespace, config: ProjectConfig) -> StateStore | None:
    path = _state_path(args, config)
    return StateStore(path) if (path / "tasks").is_dir() else None


def _signal_service(store: StateStore, sig: int) -> str:
    record = load_service(store)
    if record is None or not record.identity:
        return "no service has run here"
    identity = ProcessIdentity.from_dict(record.identity)
    if not identity.is_alive():
        return f"the recorded service (pid {identity.pid}) is not running; the request applies at its next start"
    try:
        os.kill(identity.pid, sig)
    except ProcessLookupError:
        return "the service exited meanwhile"
    return f"signalled the service (pid {identity.pid})"


def cmd_worker_start(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Run the autonomous Worker service in the foreground until stopped."""
    from .service import WorkerService, echo_stdout  # pylint: disable=import-outside-toplevel
    from .supervisor import install_termination_handlers, install_wake_handler  # pylint: disable=import-outside-toplevel
    state = ensure_state_dir(_state_path(args, config), allowed=config.allowed_state_filesystems)
    install_termination_handlers()
    install_wake_handler()
    def idle(service: Any) -> bool:  # --exit-when-idle: nothing left that the service can do alone
        return bool(service.record) and service.record.state in ("AVAILABLE", "NEEDS_ATTENTION")
    service = WorkerService(config, Path(args.repo), state, echo=echo_stdout, max_cycles=args.max_cycles or None,
                            stop_when=idle if args.exit_when_idle else None,
                            project_config=getattr(args, "project_config", None),
                            tracker=getattr(args, "tracker", None) or "local")
    return service.run()


def health_report(store: StateStore, config: ProjectConfig, now: float) -> dict[str, Any]:  # pylint: disable=too-many-locals
    """Read-only, structured health: the service (alive? responsive? state), the current agent,
    every task's scheduling status, what waits and what needs an operator; W4.6.1 R2: the AI reviews (an ERROR
    review of a feature in review needs an operator); Issue #96: plan requests and the subscription (`plans`);
    Issue #104 (B5): the shared subscription availability (`subscription`: a cooldown or a probe is a healthy wait, a
    ready task it holds back is `waiting-shared`; an unreadable record or an unattributable probe needs an operator)."""
    from .subscription_report import shared_view  # pylint: disable=import-outside-toplevel
    shared = shared_view(store, config, now)
    held = {str(e.get("task")): e for e in shared["deferred"] if e.get("component") == "task"}
    record = load_service(store)
    claims = store.list_claims()
    identity = safe_identity(record.identity) if record and record.identity else None
    alive = bool(identity and identity.is_alive())
    beat = epoch(record.heartbeat_at) if record else None
    stale_after = 3 * config.worker.heartbeat_seconds
    if record is None:
        state = "NEVER-STARTED"
    elif not alive or record.state == OFFLINE:  # gone, or stopped cleanly (its process may still be exiting)
        state = OFFLINE
    elif beat is None or now - beat > stale_after:
        state = UNRESPONSIVE
    else:
        state = record.state
    tasks: list[dict[str, Any]] = []
    for feature in store.list_features():
        if feature.state.value not in ("active", "integration", "review"):
            continue
        for task in store.load_tasks(feature).values():
            try:
                rec: Scheduling | None = load_scheduling(store, task)
            except CoordinatorError as exc:
                rec = None
                tasks.append({"task": task.id, "status": "needs-attention", "reason": str(exc)})
                continue
            claim = claims.get(task.id)
            budget = budget_view(rec, config.worker, now)  # Issue #102: launches, ordinary and subscription budgets
            entry = {"task": task.id, "role": task.role, "state": task.state.value,
                     "status": task_status(task, rec, claim, now), "launches": rec.launches,
                     "attempts": dict(rec.attempts), "next_attempt_at": iso(rec.next_attempt_at),
                     "waiting": rec.waiting, "attention": rec.attention, "budget": budget}
            if entry["status"] == "ready" and task.id in held:  # Issue #104: no launch, charge or notice used
                entry.update(status="waiting-shared", shared=held[task.id])
            refused = (budget["subscription"] or {}).get("refused")  # the policy in force: the service refuses it
            if refused and entry["status"] in ("ready", "waiting-retry", "waiting-subscription", "waiting-shared"):
                entry.update(status="needs-attention", action=OPERATOR_ACTIONS[SUBSCRIPTION],
                             reason=f"its pending subscription retry may not start: {refused} — the service holds it "
                                    "for an operator before any retry")
            if claim is not None:
                view = claim_view(claim, config.runtime)
                entry["claim"] = {"pid": view["holder_pid"], "progress": claim.get("checkpoint", {}),
                                  "heartbeat_age_seconds": view["heartbeat_age_seconds"], "watchdog": view}
            blocking = blocking_survivors(rec)
            if blocking:
                entry["blocking_processes"] = blocking
            tasks.append(entry)
    attention = [t for t in tasks if t["status"] == "needs-attention"]
    waiting = [t for t in tasks if t["status"] in ("waiting-retry", "waiting-subscription", "waiting-shared")]
    from .planning_subscription import SUBSCRIPTION_ATTENTION, cooldown, planning_view  # pylint: disable=import-outside-toplevel
    from .review_worker import review_view  # pylint: disable=import-outside-toplevel
    reviews = review_view(store)
    plans = planning_view(store)  # Issue #96: plan requests waiting for the subscription (healthy) or stopped waiting
    healthy = alive and state not in (UNRESPONSIVE, NEEDS_ATTENTION) and not attention and not any(
        r.get("feature_state") == "review" and r["category"] in ("error", "unreadable") for r in reviews) \
        and not any(p["category"] == SUBSCRIPTION_ATTENTION for p in plans) and shared["healthy"]
    return {"worker_id": record.worker_id if record else None, "state": state,
            "diagnosis": diagnose(state, record if alive else None, tasks, waiting),
            "recorded_state": record.state if record else None, "reason": record.reason if record else "",
            "alive": alive, "pid": (record.identity or {}).get("pid") if record else None,
            "host": record.host if record else None, "started_at": record.started_at if record else None,
            "heartbeat_at": record.heartbeat_at if record else None,
            "heartbeat_age_seconds": round(now - beat, 1) if beat is not None else None,
            "current": record.current if record else None, "last_error": record.last_error if record else None,
            "last_checkpoint": record.last_checkpoint if record else None,
            "counters": record.counters if record else {}, "tasks": tasks, "waiting": waiting,
            "attention": attention, "pending": sum(t["status"] in ("ready", "waiting-retry", "waiting-subscription",
                                                                    "waiting-shared", "interrupted", "orphaned",
                                                                    "running") for t in tasks),
            "control": read_control(store), "reviews": reviews, "plans": plans,
            "planning_cooldown": cooldown(store, now), "subscription": shared, "healthy": healthy}


def cmd_worker_status(args: argparse.Namespace, config: ProjectConfig) -> int:
    """One screen: the service, the current agent, waits and attention (read-only)."""
    store = _readonly_store(args, config)
    if store is None:
        _print(f"no coordinator state at {_state_path(args, config)}")
        return 0
    report = health_report(store, config, time.time())
    _print(f"worker {report['worker_id'] or '-'}: {report['state']} — {report['reason']}")
    _print(f"  alive {report['alive']} (pid {report['pid']}), heartbeat {report['heartbeat_age_seconds']}s ago, "
           f"healthy {report['healthy']}; control {report['control'] or '{}'}")
    current = report["current"]
    if current:
        _print(f"  current: {current['task']} ({current['role']} → {current['agent']}, model {current['model']}), "
               f"step {current.get('step') or '-'}, launch {current['launch']}, since {current['started_at']}")
    if report["last_checkpoint"]:
        _print(f"  last checkpoint: {report['last_checkpoint']}")
    if report["last_error"]:
        _print(f"  last error: {report['last_error']}")
    for task in report["tasks"]:
        _print(f"  {task['task']:40s} {task['status']:20s} launches {task.get('launches', '-')} "
               f"attempts {task.get('attempts', {})}" + (f" next {task['next_attempt_at']}" if task.get(
                   "next_attempt_at") else ""))
        if task.get("budget"):  # Issue #102
            _print(f"    {budget_line(task['budget'])}")
        if task.get("shared"):  # Issue #104 (B5)
            _print(f"    {deferral_line(task['shared'])}")
    for review in report["reviews"]:
        _print(f"  {_review_line(review)}")
    _print_cooldown(store, "  ")
    _print_plans(store, report.get("plans", []), "  ")
    for line in view_lines(report["subscription"], deferred=False):  # Issue #104 (B5): scopes, clears pending
        _print(f"  {line}")
    if config.github.integration.worker.enabled:   # W4.7 M6: the open integration jobs as the Worker sees them
        from .integration_worker import schedule_view, status_line  # pylint: disable=import-outside-toplevel
        for row in schedule_view(store, config, time.time()):
            _print(f"  {status_line(row)}")
    return 0


def _review_line(review: dict[str, Any]) -> str:
    """W4.6.1 R2: one AI review as `worker status` shows it (never a prompt, a credential or model text)."""
    process = review.get("process") or {}
    text = (f"review {review['feature']}: {review['category']}" + (f" {review['outcome']}" if review.get("outcome")
                                                                   else "")
            + (f" — PR #{review['pr']} head {str(review.get('head'))[:12]}, entry {review.get('entry')}, attempts "
               f"{review.get('attempts')}" if review.get("pr") and review.get("entry") else "")
            + (f" — PR #{review['pr']} (no review entry yet)" if review.get("pr") and not review.get("entry") else ""))
    if process:
        text += f"; reviewer process {process.get('pid') or '-'} {process['state']} (deadline {process['deadline']})"
    if review.get("unavailable_since"):
        text += f"; reviewer unavailable since {review['unavailable_since']}"
    if review.get("subscription"):  # W4.8.2
        from .review_subscription import wait_text  # pylint: disable=import-outside-toplevel
        text += f"; {wait_text(review['subscription'])}"
    if review.get("shared"):  # Issue #104 (B5)
        text += f"; {deferral_line(review['shared'])}"
    if review["category"] in ("error", "invalidated", "unreadable", "request-changes") and review.get("reason"):
        text += f"; {review['reason']}"
    return text


def _print_cooldown(store: StateStore, indent: str = "") -> bool:
    """W4.8.2: the coordinator-wide reviewer cooldown while it lasts (True when printed)."""
    from .review_subscription import cooldown, local_time  # pylint: disable=import-outside-toplevel
    flag = cooldown(store, time.time())
    if flag:
        _print(f"{indent}reviewer subscription cooldown until {flag.get('until')} ({local_time(flag['until_epoch'])}): "
               f"no AI review request before then (set by {flag.get('feature')} / {flag.get('review')}: "
               f"{flag.get('message')})")
    return bool(flag)


def _print_plans(store: StateStore | None, rows: list[dict[str, Any]], indent: str = "",
                 categories: tuple[str, ...] = ("waiting-subscription", "waiting-shared",
                                                "subscription-attention")) -> bool:
    """Issue #96: the plan requests in *categories* and the planner's subscription cooldown (True when printed)."""
    from .planning_subscription import cooldown, cooldown_line, status_lines  # pylint: disable=import-outside-toplevel
    shown = [row for row in rows if row["category"] in categories]
    for row in shown:
        for line in status_lines(row):
            _print(f"{indent}{line}")
    cool = cooldown(store, time.time()) if store is not None and "waiting-subscription" in categories else None
    if cool:  # the subscription's, not a request's: it may outlast every pending request
        _print(f"{indent}{cooldown_line(cool)}")
    return bool(shown or cool)


def cmd_worker_health(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Structured health (read-only). Exit 0 only when the service is alive, responsive and
    nothing needs an operator."""
    store = _readonly_store(args, config)
    if store is None:
        _print(json.dumps({"state": "NO-STATE", "healthy": False}))
        return 1
    report = health_report(store, config, time.time())
    _print(json.dumps(report, indent=2, sort_keys=True, default=str) if args.json else
           f"{report['state']}: {'healthy' if report['healthy'] else 'NOT healthy'} — {report['reason']}; "
           f"pending {report['pending']}, waiting {len(report['waiting'])}, attention {len(report['attention'])}"
           + "".join(f"; planning #{p['issue']}: {p['category']}" for p in report.get("plans", []))
           + (f"; {summary(report['subscription'])}" if summary(report["subscription"]) else ""))
    return 0 if report["healthy"] else 1


def cmd_worker_waiting(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Tasks waiting for a retry or a subscription (read-only)."""
    store = _readonly_store(args, config)
    report = health_report(store, config, time.time()) if store else {"waiting": []}
    for task in report["waiting"]:
        if task["status"] == "waiting-shared":  # Issue #104 (B5): held back before any launch, charge or notice
            _print(f"{task['task']}: waiting-shared — {deferral_line(task['shared'])}; attempts {task['attempts']}")
        else:
            _print(f"{task['task']}: {task['status']} until {task['next_attempt_at']} — "
                   f"{(task.get('waiting') or {}).get('reason', '')}; attempts {task['attempts']}")
        if task.get("budget"):  # Issue #102
            _print(f"  {budget_line(task['budget'])}")
    reviews = [r for r in report.get("reviews", []) if r.get("feature_state") == "review" and r["category"] in (
        "pending", "running", "held", "reviewer-unavailable", "waiting-subscription", "waiting-shared",
        "request-changes")]
    for review in reviews:
        _print(_review_line(review))
    cooling = _print_cooldown(store) if store else False
    planning = _print_plans(store, report.get("plans", []), categories=("waiting-subscription", "waiting-shared"))
    shared = view_lines(report["subscription"], deferred=False) if store else []
    for line in shared:  # Issue #104 (B5): a healthy wait — never an execution failure
        _print(line)
    if not report["waiting"] and not reviews and not cooling and not planning and not shared:
        _print("nothing is waiting")
    return 0


def cmd_worker_attention(args: argparse.Namespace, config: ProjectConfig) -> int:
    """What needs an operator decision (read-only). Exit 1 when anything does."""
    store = _readonly_store(args, config)
    report = health_report(store, config, time.time()) if store else {"attention": [], "state": "NO-STATE"}
    for task in report["attention"]:
        attention = task.get("attention") or {}
        _print(f"{task['task']}: {attention.get('category', task.get('state'))} — "
               f"{attention.get('reason', task.get('reason', 'held for a human'))}")
        if task.get("budget"):  # Issue #102
            _print(f"  {budget_line(task['budget'])}")
        default = f"see `python -m feature_coordinator recover {task['task']}`"
        _print(f"  action: {attention.get('action') or task.get('action') or default}")
    reviews = [r for r in report.get("reviews", []) if r.get("feature_state") == "review" and r["category"] in (
        "error", "unreadable")]
    for review in reviews:  # W4.6.1 R2: an ERROR review is never retried automatically
        _print(_review_line(review))
        _print(f"  action: `python -m feature_coordinator github review show {review['feature']}`, then `github review "
               f"retry {review['feature']} --reason … --apply`, or review and merge (or close) the PR by hand")
    plans = _print_plans(store, report.get("plans", []), categories=("subscription-attention",))  # Issue #96
    shared = (report.get("subscription") or {}).get("attention") or []
    for item in shared:  # Issue #104 (B5): an unreadable record, a probe no process can be found for
        _print(f"shared subscription availability: {item['reason']}")
        _print(f"  action: {item['action']}")
    if report.get("state") == "NEEDS_ATTENTION" and not report["attention"]:
        _print(f"worker: {report.get('reason')}")
    if not report["attention"] and not reviews and not plans and not shared \
            and report.get("state") != "NEEDS_ATTENTION":
        _print("nothing needs attention")
        return 0
    return 1


def cmd_worker_control(args: argparse.Namespace, config: ProjectConfig) -> int:
    """pause / resume / stop: record the request, wake (or SIGTERM) the recorded service."""
    store = StateStore(ensure_state_dir(_state_path(args, config), allowed=config.allowed_state_filesystems))
    if args.worker_command == "pause":
        write_control(store, pause=True, pause_reason=args.reason)
        _print(f"pause requested: no new work is started; {_signal_service(store, signal.SIGUSR1)}")
    elif args.worker_command == "resume":
        write_control(store, pause=False, pause_reason=None)
        _print(f"resume requested; {_signal_service(store, signal.SIGUSR1)}")
    elif args.after_current:
        write_control(store, stop="after-current")
        _print(f"stop requested after the active task; {_signal_service(store, signal.SIGUSR1)}")
    else:
        write_control(store, stop="graceful")
        _print(f"graceful stop requested (the active agent is cancelled; checkpoints stay); "
               f"{_signal_service(store, signal.SIGTERM)}")
    return 0


def cmd_worker_reset(args: argparse.Namespace, config: ProjectConfig) -> int:
    """An operator decision: clear a task's retry budgets, waits and attention (FAILED → READY). Issue #102: also
    its ordinary charges and subscription recovery window; its launch count (the launch identity) goes on."""
    store = StateStore(ensure_state_dir(_state_path(args, config), allowed=config.allowed_state_filesystems))
    task = store.load_task(args.task)
    rec = load_scheduling(store, task)
    _print(f"{task.id}: {task.state.value}; {budget_line(budget_view(rec, config.worker, time.time()))}; attempts "
           f"{rec.attempts}, next {iso(rec.next_attempt_at)}, attention {rec.attention}")
    if not args.apply:
        _print("dry run — pass --apply to reset its budgets and attention" +
               (" and make it ready again" if task.state is TaskState.FAILED else ""))
        return 0
    with store.transaction():
        task = store.load_task(args.task)
        rec = load_scheduling(store, task)
        view = budget_view(rec, config.worker, time.time())
        rec.history = (rec.history + [{"at": iso(time.time()), "launch": None, "category": "operator-reset",
                                       "reason": f"budgets reset ({budget_line(view)[:200]}, attempts {rec.attempts})",
                                       "state": task.state.value}])[-20:]
        operator_reset(rec)  # Issue #102: every budget and the recovery window; `launches` goes on
        store.save_record("scheduling", rec)
        if task.state is TaskState.FAILED:
            transition_task(task, TaskState.READY, "worker retry budgets reset by the operator")
            store.save_task(task)
        store.append_event("worker-retries-reset", task=task.id, actor="operator", launches=rec.launches,
                           ordinary_before=view["ordinary_used"], exempt_before=view["exempt_launches"])
    _print(f"{task.id}: budgets and attention cleared; state {store.load_task(task.id).state.value}")
    return 0


def _unit_project_config(args: argparse.Namespace) -> Path | None:
    """`systemd-unit --config`, else the global `--project-config`; both given must be the same file."""
    own, inherited = (Path(p).resolve() if p else None for p in (args.config, args.project_config))
    if own and inherited and own != inherited:
        raise ConfigError(f"conflicting project configurations: `systemd-unit --config {own}` and the global "
                          f"`--project-config {inherited}`; give only one of them, or the same file to both")
    return own or inherited


def _unit_path() -> str:
    """The unit's PATH: the directories where UNIT_EXECUTABLES are found, then the system defaults.

    A directory is kept as found: a symlink such as Snap's /snap/bin/gh is not resolved. One
    that is a system default keeps its place there, so /usr/bin/gh does not move /usr/bin ahead
    of /usr/local/bin. Duplicates are removed."""
    found = (shutil.which(name) for name in UNIT_EXECUTABLES)
    dirs = (str(Path(os.path.abspath(exe)).parent) for exe in found if exe)
    return ":".join(dict.fromkeys([*(d for d in dirs if d not in UNIT_SYSTEM_PATH), *UNIT_SYSTEM_PATH]))


def cmd_worker_unit(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Print the systemd --user unit for this checkout (NOT installed, enabled or started).

    Explicit global `--state-dir`, `--project-config` (or `--config`) and `--tracker` are carried
    into ExecStart as global options, in that order, before `worker start`. Without them,
    ExecStart has none: the service uses the default state directory, the built-in
    configuration and the local tracker."""
    del config
    repo = Path(args.repo).resolve()
    python = Path(os.path.abspath(args.python or sys.executable))  # normalized; a venv symlink is kept
    project = _unit_project_config(args)
    state = Path(args.state_dir).resolve() if args.state_dir else None  # the service runs in @REPO@, not here
    tracker = getattr(args, "tracker", None)
    text = UNIT_TEMPLATE.read_text(encoding="utf-8")
    for key, value in {"@REPO@": str(repo), "@PYTHON@": str(python), "@PATH@": _unit_path(),
                       "@STATE_ARG@": f" --state-dir {state}" if state else "",
                       "@CONFIG_ARG@": f" --project-config {project}" if project else "",
                       "@TRACKER_ARG@": f" --tracker {tracker}" if tracker else ""}.items():
        text = text.replace(key, value)
    _print(text.rstrip("\n"))
    if not project:
        sys.stderr.write("note: without --config (or the global --project-config) the built-in configuration is "
                         "used, where worker.autonomous.enabled is false: the service would refuse to start "
                         "(exit 78)\n")
    return 0


def register(sub: Any) -> None:
    """Add `python -m feature_coordinator worker …`."""
    worker = sub.add_parser("worker", help="W4: the autonomous Worker service (start, status, health, pause, …)")
    commands = worker.add_subparsers(dest="worker_command", required=True)
    start = commands.add_parser("start", help="run the service in the foreground until stopped")
    start.add_argument("--max-cycles", type=int, default=0, help="stop after N cycles (tests, diagnostics)")
    start.add_argument("--exit-when-idle", action="store_true",
                       help="stop when nothing is left to do (AVAILABLE / NEEDS_ATTENTION; tests, soak runs)")
    start.set_defaults(func=cmd_worker_start)
    commands.add_parser("status", help="state, current agent, waits, attention (read-only)") \
        .set_defaults(func=cmd_worker_status)
    health = commands.add_parser("health", help="structured health (read-only; exit 1 unless healthy)")
    health.add_argument("--json", action="store_true")
    health.set_defaults(func=cmd_worker_health)
    commands.add_parser("waiting", help="tasks waiting for a retry or a subscription (read-only)") \
        .set_defaults(func=cmd_worker_waiting)
    commands.add_parser("attention", help="what needs an operator (read-only; exit 1 if anything)") \
        .set_defaults(func=cmd_worker_attention)
    pause = commands.add_parser("pause", help="stop scheduling new work (the active agent finishes)")
    pause.add_argument("--reason", default="operator pause")
    pause.set_defaults(func=cmd_worker_control)
    commands.add_parser("resume", help="schedule work again").set_defaults(func=cmd_worker_control)
    stop = commands.add_parser("stop", help="graceful stop (cancel the active agent; checkpoints stay)")
    stop.add_argument("--after-current", action="store_true", help="let the active task finish first")
    stop.set_defaults(func=cmd_worker_control)
    reset = commands.add_parser("reset-retries", help="an operator decision: clear a task's budgets and attention")
    reset.add_argument("task")
    reset.add_argument("--apply", action="store_true")
    reset.set_defaults(func=cmd_worker_reset)
    from .subscription_commands import register as register_subscription  # pylint: disable=import-outside-toplevel
    register_subscription(commands)  # Issue #104: `worker subscription status | clear`
    unit = commands.add_parser("systemd-unit", help="print the systemd --user unit (nothing is installed)")
    unit.add_argument("--config", default=None,
                      help="the project configuration the service runs with (default: the global --project-config)")
    unit.add_argument("--python", default=None, help="interpreter (default: this one)")
    unit.set_defaults(func=cmd_worker_unit)
