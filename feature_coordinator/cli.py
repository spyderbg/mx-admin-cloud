"""`python -m feature_coordinator` — the feature coordinator's CLI (Phases 2–4).

Global options: --repo PATH (default: this checkout), --state-dir PATH (default: the D-12
state directory), --project-config FILE (default: the built-in configuration),
--tracker local|github (default: `local` for feature operations, `github` for the `github`
commands). Every command that changes something is a DRY RUN unless --apply is given.

Inspection:
    doctor [--apply]        state directory checks; --apply creates it and runs the flock self-test
    config [--config FILE]  validate a configuration; check it equals the built-in one
    providers               provider per role; remote Qwen limits and gates (never connects)
    runners                 probe the installed claude/codex CLIs (--version/--help only) and bwrap;
                            report what blocks real runs (sandbox dependencies, broker credential)
    sandbox-check [--role R] [--apply]
                            show each role's sandbox; --apply runs the containment and the network/
                            credential isolation self-tests in a DISPOSABLE repository
    worker-check [--apply]  W1: is this Worker eligible for real agent execution? (no model call)
    status                  features, tasks, claims (live / stale / heartbeat age), cancel requests
    demo                    the mock end-to-end feature in a temporary repository
    subscription-smoke [--apply] [--workdir DIR]
                            W2: bounded REAL smoke test with the subscription logins (dry run unless
                            --apply; --apply needs operator approval)
Gates (always sandboxed: checkout read-only, no network):
    gate NAME [--base REF] [--apply]      run one gate against --repo
    lint-report NAME [--apply]            current Pylint findings of a lint gate, by symbol
Feature operations (on --repo / --state-dir):
    plan SPEC [--apply]     validate (and record) a feature and its tasks
    activate FEATURE [--apply]            create the feature branch (requires quiescence)
    launch TASK [--apply]   run one task with its real runner (runtime.execution_backend), supervised
    work FEATURE [--apply] [--max-parallel N] [--max-attempts N] [--integrate]
                            W2: one Worker drives the whole feature: ready tasks run concurrently
                            (one per role), dependents follow, each task launched at most N times
    stop TASK               ask the running worker to stop; the task returns to ready
    recover [--apply]       reclaim tasks of dead workers; report unresponsive (and, W3, orphaned) ones
W4 autonomous Worker service (see `worker --help`; docs_agents/coordination/worker-autonomy.md):
    worker start | status | health | waiting | attention | pause | resume | stop | reset-retries TASK
           | systemd-unit       status/health/waiting/attention are read-only; start runs in the foreground
W3 checkpoints (multi-step tasks; see `checkpoints --help`):
    checkpoints TASK [--json]             steps done / remaining, checkpoints, Git consistency (read-only)
    recover TASK [--show-prompt] [--apply] [--terminate-orphans] [--abandon-pending] [--redo-from STEP]
                            preview (default) or perform the recovery of one interrupted task
    integrate FEATURE [--apply]           the quiescent integration barrier → PR candidate
    hold TASK --reason R [--apply] / release TASK [--apply]
                            human escalation (needs-human); only a release resumes the task
Security S1 workspace hold (see `workspace --help`; workspace_hold.py):
    workspace status [--json]             the hold and its reference, executions in flight, untrusted
                                          sensitive entries with their paths (read-only)
    workspace resolve [--apply --hold REF] [--accept --reason TEXT]
                            lift exactly the hold REF once the residue is remediated (or record the
                            state as the baseline; never the security policy); never changes a file
W4.7 integration jobs of EXISTING branches/PRs (M1; see `integration --help`):
    integration intake --source-repo R --source-ref B --source-sha SHA --base dev --base-sha SHA --issue N
                [--pr N] [--apply] [--json]   read-only checks; --apply records the job (no Git write)
    integration status [--job J] [--json] | abort --job J --reason TEXT [--apply] [--json]
GitHub Issues (Phase 4; see `python -m feature_coordinator github --help`):
    github status | labels | sync | reconcile | inspect | owned | deps | test-lifecycle | cleanup-test
    github intake show N | poll [--apply] | status
                            W4.3.1: an Issue approved with `/worker approve` becomes a Worker task
    github publish status | poll [FEATURE…] [--apply] | reset FEATURE [--apply]
                            W4.3.3: that task's feature is integrated, pushed and opened as ONE Draft
                            PR; once a person merged it, it is completed and its Issue closed

Only `github publish poll --apply` (and the Worker service), with github.publish.enabled, pushes a
branch or opens a pull request — the feature branch and Draft PR of an approved GitHub Issue, never
anything else; nothing ever merges. Nothing is sent to the remote Qwen server. GitHub Issue writes
need --apply and stay within github.write_scope (test features only in Phase 4).
`bwrap` runner sandboxes never share the host network, and no runner login or API key is placed in
them: the CLI reaches its model only through the host-side broker (W1, D-20/D-21).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from .autonomy import EXIT_DO_NOT_RESTART
from .claims import heartbeat_age
from .config import ProjectConfig, default_config, load_config
from .errors import ConfigError, CoordinatorError
from .locks import ProcessIdentity
from .model import Task, validate_dag
from .providers import OpenAICompatibleProfile, check_transport, resolve_endpoint
from .statedir import check_filesystem, ensure_state_dir, flock_self_test, mount_for, resolve_state_dir
from .store import StateStore
from .workflow import FeatureSpec

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = REPO_ROOT / "docs_agents" / "coordination" / "project-config.example.yaml"


def _print(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def _state_dir(args: argparse.Namespace, config: ProjectConfig) -> Path:
    return Path(args.state_dir) if getattr(args, "state_dir", None) else resolve_state_dir(app_dir=config.state_app_dir)


def cmd_doctor(args: argparse.Namespace, config: ProjectConfig) -> int:
    """State directory diagnostics."""
    state_dir = _state_dir(args, config)
    mount = mount_for(state_dir)
    _print(f"state directory: {state_dir} ({'exists' if state_dir.exists() else 'not created yet'})")
    _print(f"filesystem:      {mount.fs_type} on {mount.mount_point}")
    check_filesystem(state_dir, allowed=config.allowed_state_filesystems)
    _print("suitability:     OK (local filesystem with flock support)")
    if not args.apply:
        _print("dry run: pass --apply to create the directory (0700) and run the flock self-test")
        return 0
    ensure_state_dir(state_dir, allowed=config.allowed_state_filesystems)
    _print("directory:       ready (mode 0700, owner checked, subdirectories present)")
    flock_self_test(state_dir)
    _print("flock self-test: OK (a second process was excluded, then admitted after release)")
    return 0


def cmd_config(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Validate a configuration file against the built-in configuration."""
    loaded = load_config(Path(args.config))
    same = loaded == config
    _print(f"{args.config}: valid; {'identical to' if same else 'DIFFERENT from'} the built-in configuration")
    for name, role in loaded.roles.items():
        profile = loaded.provider_for(name)
        model = loaded.model_for(name) or (profile.default_model if isinstance(profile, OpenAICompatibleProfile)
                                           else "CLI default")
        _print(f"  {name:12s} provider={role.provider:12s} model={model:12s} "
               f"{'enabled ' if role.enabled else 'DISABLED'} owned={list(role.owned)} excluded={list(role.excluded)}")
    _print(f"  execution backend: {loaded.runtime.execution_backend}; python: {loaded.runtime.python_interpreter}")
    w = loaded.worker
    _print(f"  worker service: {'ENABLED' if w.autonomous_enabled else 'disabled'}; max_parallel {w.max_parallel}; "
           f"launches/task {w.max_launches_per_task}; transient {w.transient_max_attempts}x "
           f"({w.transient_initial_delay_seconds}-{w.transient_max_delay_seconds}s); subscription "
           f"{w.subscription_max_rechecks}x{w.subscription_recheck_interval_seconds}s within "
           f"{w.subscription_max_wait_seconds}s; validation auto-fix "
           f"{'on' if w.validation_auto_fix_enabled else 'off'}")
    return 0 if same else 1


def cmd_providers(_args: argparse.Namespace, config: ProjectConfig) -> int:
    """Provider per role; remote endpoint gates without connecting."""
    for name, role in config.roles.items():
        profile = config.providers[role.provider]
        _print(f"{name:12s} → {profile.name} ({profile.kind.value})")
    for profile in config.providers.values():
        if not isinstance(profile, OpenAICompatibleProfile):
            continue
        _print(f"\n{profile.name}: model {profile.default_model} ({profile.display_name})")
        _print(f"  context {profile.context_window_tokens}, output {profile.max_output_tokens}, declared input "
               f"{profile.declared_max_input_tokens} → hard input {profile.hard_max_input_tokens}, working cap "
               f"{profile.effective_max_input_tokens}")
        declared = sorted(k for k, v in profile.declared_capabilities.items() if v)
        _print(f"  declared capabilities: {declared}; validated: {sorted(profile.validated_capabilities) or 'none'}")
        try:
            endpoint = resolve_endpoint(profile, os.environ)
        except CoordinatorError as exc:
            _print(f"  endpoint: {exc}")
            continue
        _print(f"  endpoint: {profile.base_url_env} is set "
               f"(scheme {endpoint.scheme}, loopback {endpoint.is_loopback}); "
               f"model {endpoint.model}; API key {'set' if endpoint.api_key else 'not set'}")
        try:
            check_transport(profile, endpoint, carries_code=True)
            _print("  transport gate for code-bearing requests: allowed")
        except CoordinatorError as exc:
            _print(f"  transport gate for code-bearing requests: BLOCKED — {exc}")
    return 0


def cmd_plan(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Validate a feature spec without writing anything."""
    path = Path(args.spec)
    text = path.read_text(encoding="utf-8")
    if path.suffix in (".yaml", ".yml"):
        import yaml  # pylint: disable=import-outside-toplevel
        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    spec = FeatureSpec.from_mapping(data)
    branch = config.branch_for(spec.slug)
    tasks = {f"{spec.slug}.{t.key}": Task(id=f"{spec.slug}.{t.key}", feature_id=spec.slug, role=t.role, title=t.title,
                                          depends_on=tuple(f"{spec.slug}.{d}" for d in t.depends_on),
                                          required_gates=t.required_gates, steps=t.steps)
             for t in spec.tasks}
    order = validate_dag(tasks)
    unknown = sorted({g for t in spec.tasks for g in t.required_gates} - set(config.gate_names))
    if unknown:
        raise CoordinatorError(f"unknown gates {unknown}")
    _print(f"dry run — feature {spec.slug!r}: branch {branch} from {spec.base_branch or config.base_branch}; "
           f"PR policy {config.pr_policy}")
    for task_id in order:
        task = tasks[task_id]
        provider = config.provider_for(task.role)
        _print(f"  {task_id:40s} role={task.role:12s} runner={provider.name:12s} after={list(task.depends_on)} "
               f"gates={list(task.required_gates)}" + (f" steps={[s.key for s in task.steps]}" if task.steps else ""))
    if not getattr(args, "apply", False):
        _print("dry run — nothing was written (pass --apply to record the feature)")
        return 0
    from .operations import build_coordinator  # pylint: disable=import-outside-toplevel
    state_dir = _ensure_state(args, config)
    coord = build_coordinator(config, Path(args.repo), state_dir, tracker_kind=args.tracker or "local")
    feature = coord.plan(spec)
    _print(f"recorded feature {feature.id} ({feature.state.value}) with {len(feature.task_ids)} task(s)")
    board = coord.last_board_sync
    if board is not None:
        _print(f"project board: {len(board.added) + len(board.adopted)} item(s) added; "
               + ("ok" if board.ok else f"deferred: {board.deferred or board.protected}"))
    return 0


def _ensure_state(args: argparse.Namespace, config: ProjectConfig) -> Path:
    return ensure_state_dir(_state_dir(args, config), allowed=config.allowed_state_filesystems)


def cmd_status(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Read-only view of the coordinator state."""
    state_dir = _state_dir(args, config)
    if not (state_dir / "features").is_dir():
        _print(f"no coordinator state yet at {state_dir}")
        return 0
    store = StateStore(state_dir)
    if not store.list_features() and not store.list_claims():
        _print(f"no features or claims recorded in {state_dir}")
    from .checkpoints import progress_line  # pylint: disable=import-outside-toplevel
    for feature in store.list_features():
        _print(f"{feature.id}: {feature.state.value} on {feature.branch}")
        for task in store.load_tasks(feature).values():
            steps = progress_line(store, task)
            _print(f"  {task.id:40s} {task.state.value:12s} {task.blocked_reason}" + (f"  [{steps}]" if steps else ""))
    for task_id, record in store.list_claims().items():
        alive = ProcessIdentity.from_dict(record["identity"]).is_alive()
        age = heartbeat_age(record)
        stale = age is not None and age > config.runtime.stale_heartbeat_seconds
        state = ("live, UNRESPONSIVE" if stale else "live") if alive else "STALE (recoverable)"
        _print(f"claim {task_id}: role {record['role']} pid {record['identity']['pid']} {state}; "
               f"heartbeat {age:.0f}s ago" if age is not None else f"claim {task_id}: {state}")
        if store.get_flag(f"cancel-{task_id}"):
            _print(f"  stop requested for {task_id}")
    from .workspace_hold import describe, hold_of  # pylint: disable=import-outside-toplevel
    hold = hold_of(store, Path(args.repo))
    if hold is not None:
        _print(f"WORKSPACE HOLD: {describe(hold)}")
    return 0


def cmd_demo(_args: argparse.Namespace, _config: ProjectConfig) -> int:
    """Run the mock end-to-end feature in a temporary repository."""
    from .demo import run_demo  # pylint: disable=import-outside-toplevel
    report = run_demo()
    for step in report["steps"]:
        _print(f"- {step}")
    _print(f"\nbranches {report['branches']}; commits on the feature branch: {len(report['commits'])}; "
           f"pull requests: {report['pull_requests']}; all tasks verified: {report['all_verified']}; "
           f"foreign bug-workflow issue untouched: {report['foreign_issue_untouched']}")
    return 0 if report["all_verified"] and report["pull_requests"] == 1 else 1


def build_parser() -> argparse.ArgumentParser:
    """The argument parser."""
    parser = argparse.ArgumentParser(prog="python -m feature_coordinator", description=__doc__.split("\n\n", 1)[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    parser.add_argument("--repo", default=str(REPO_ROOT), help="the checkout to operate on")
    parser.add_argument("--state-dir", default=None, help="coordinator state directory (default: D-12 location)")
    parser.add_argument("--project-config", default=None, help="project configuration YAML (default: built-in)")
    parser.add_argument("--tracker", choices=("local", "github"), default=None,
                        help="issue tracker: the local JSON tracker or real GitHub Issues "
                             "(default: local; `github` for the github commands)")
    sub = parser.add_subparsers(dest="command", required=True)
    doctor = sub.add_parser("doctor", help="check (and with --apply, create) the state directory")
    doctor.add_argument("--apply", action="store_true", help="create the directory and run the flock self-test")
    doctor.set_defaults(func=cmd_doctor)
    cfg = sub.add_parser("config", help="validate a project configuration file")
    cfg.add_argument("--config", default=str(EXAMPLE_CONFIG), help="YAML file (default: the documented example)")
    cfg.set_defaults(func=cmd_config)
    sub.add_parser("providers", help="show provider profiles and gates (no connection)") \
        .set_defaults(func=cmd_providers)
    plan = sub.add_parser("plan", help="validate (and with --apply, record) a feature spec")
    plan.add_argument("spec", help="feature spec, YAML or JSON")
    plan.add_argument("--apply", action="store_true", help="record the feature and its tasks")
    plan.set_defaults(func=cmd_plan)
    from .commands import register  # pylint: disable=import-outside-toplevel
    register(sub)
    from .worker_commands import register as register_worker  # pylint: disable=import-outside-toplevel
    register_worker(sub)
    from .checkpoint_commands import register as register_checkpoints  # pylint: disable=import-outside-toplevel
    register_checkpoints(sub)
    from .service_commands import register as register_service  # pylint: disable=import-outside-toplevel
    register_service(sub)
    from .integration_commands import register as register_integration  # pylint: disable=import-outside-toplevel
    register_integration(sub)
    from .workspace_commands import register as register_workspace  # pylint: disable=import-outside-toplevel
    register_workspace(sub)
    from .github_commands import register as register_github  # pylint: disable=import-outside-toplevel
    from .project_commands import register as register_project  # pylint: disable=import-outside-toplevel
    from .intake_commands import register as register_intake  # pylint: disable=import-outside-toplevel
    from .publish_commands import register as register_publish  # pylint: disable=import-outside-toplevel
    from .planning_commands import register as register_planning  # pylint: disable=import-outside-toplevel
    from .review_commands import register as register_review  # pylint: disable=import-outside-toplevel
    from .repair_commands import register as register_repair  # pylint: disable=import-outside-toplevel
    from .revision_commands import register as register_revision  # pylint: disable=import-outside-toplevel
    from .automerge_commands import register as register_merge  # pylint: disable=import-outside-toplevel
    github = register_github(sub)
    register_project(github)
    register_intake(github)
    register_publish(github)
    register_planning(github)
    register_review(github)
    register_repair(github)
    register_revision(github)
    register_merge(github)
    sub.add_parser("status", help="show coordinator state (read-only)").set_defaults(func=cmd_status)
    sub.add_parser("demo", help="run the mock end-to-end feature in a temporary repository").set_defaults(func=cmd_demo)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point."""
    args = build_parser().parse_args(argv)
    try:
        config = load_config(Path(args.project_config)) if args.project_config else default_config()
        return int(args.func(args, config))
    except (CoordinatorError, OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        # A refused configuration (e.g. a stale project file) is not retried by the systemd unit.
        worker_start = (args.command, getattr(args, "worker_command", None)) == ("worker", "start")
        return EXIT_DO_NOT_RESTART if worker_start and isinstance(exc, ConfigError) else 1
