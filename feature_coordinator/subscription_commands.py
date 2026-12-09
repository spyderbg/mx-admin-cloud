"""Issue #104 (B2, B5): the operator's view, explicit clear and rebuild of the shared subscription availability.

    python -m feature_coordinator worker subscription status [--json]
    python -m feature_coordinator worker subscription clear SCOPE --reason TEXT [--apply] [--json]
    python -m feature_coordinator worker subscription rebuild --reason TEXT [--new-key] [--apply --quiescent] [--json]

`status` is read-only: it never creates the state, the key or the record. B5: per scope (redacted) its state and what
it means (cooling, probe due, probing, a probe not settled or abandoned, a probe no process can be found for), the
observation it ends with, the next eligible covered launch, the probe and its holder, what is deferred now, pending
clears, an unreadable record or scope key — and the operator action of each (subscription_report.shared_view).
`rebuild` is the action for an UNREADABLE or MISSING record (subscription_ledger.rebuild: a DRY RUN unless --apply;
the original is kept aside and replaced atomically by a replay of events.jsonl plus the run-bound component evidence,
subscription_runs.run_evidence; every scope stays out of AVAILABLE until a probe or a clear verifies it). A lost scope
key is restored from a backup; `--new-key` only when none exists (every account probes again). Neither ever runs
implicitly. Both need a QUIESCENT coordinator: --apply requires --quiescent — the operator's confirmation that the
Worker is paused and stopped and no foreground Coordinator, planner, reviewer, smoke or task launch remains — and is
refused (dry runs report it too) while the Worker's recorded service lives, a recorded service is not paused, or a
covered run or probe may still be active or starting (subscription_ledger.live_runs).

`clear` is a DRY RUN unless --apply; it needs a reason and is recorded with its actor. It settles every observation of
SCOPE recorded so far as `cleared`
(nothing observed before it is ever re-added) and drops a probe reservation. It is the only way to end a shared
cooldown early: restart, pause, resume, stop, `worker reset-retries`, `github review retry` and a re-added
`worker:plan` never do. It does not touch any component's LOCAL cooldown or recovery budget. SCOPE is the full scope
id or its shown form (`claude-code #1a2b3c4d` / `#1a2b3c4d` / `1a2b3c4d`) when that names exactly one scope. Output
never contains identity material.
"""

from __future__ import annotations

import argparse
import getpass
import json
import time
from pathlib import Path
from typing import Any

from .autonomy import load_service, read_control
from .config import ProjectConfig
from .errors import CoordinatorError
from .statedir import ensure_state_dir, resolve_state_dir
from .store import StateStore
from .locks import ProcessIdentity
from .subscription_ledger import clear, complete_clears, live_runs, load, rebuild
from .subscription_report import deferral_line, scope_line, shared_view
from .subscription_runs import run_evidence
from .subscription_scope import SCOPE_PREFIX


def _print(text: str = "") -> None:
    print(text, flush=True)


def _state(args: argparse.Namespace, config: ProjectConfig) -> Path:
    return Path(args.state_dir) if args.state_dir else resolve_state_dir(app_dir=config.state_app_dir)


def _scope(record: Any, wanted: str) -> str:
    """The one scope *wanted* names (CoordinatorError when none or several)."""
    text = wanted.strip().removeprefix("claude-code").strip().removeprefix("#")
    found = [s for s in record.scopes
             if s == wanted or (len(text) >= 8 and s.removeprefix(SCOPE_PREFIX).startswith(text))]
    if len(found) != 1:
        raise CoordinatorError(f"{wanted!r} names {'no' if not found else 'more than one'} scope of the shared "
                               "subscription availability (`worker subscription status`)")
    return found[0]


def _line(row: dict[str, Any]) -> str:
    text = scope_line(row)
    if row["resolved"]:
        text += f"; last recovered {row['resolved']['at']} by {row['resolved']['holder']}"
    if row["cleared"]:
        text += f"; last cleared {row['cleared']['at']} by {row['cleared']['actor']}: {row['cleared']['reason']}"
    return text


def cmd_status(args: argparse.Namespace, config: ProjectConfig) -> int:
    """The shared availability per scope (read-only; see the module docstring)."""
    path = _state(args, config)
    shown = shared_view(StateStore(path), config, time.time()) if (path / "tasks").is_dir() else shared_view(
        _Nothing(path), config, time.time())
    if args.json:
        _print(json.dumps(shown, indent=2, sort_keys=True, default=str))
        return 0
    inactive = shown["inactive_because"]
    _print(f"shared subscription availability: {'active' if not inactive else 'INACTIVE — ' + inactive}")
    for item in shown["attention"]:
        _print(f"  NEEDS ATTENTION: {item['reason']}")
        _print(f"    action: {item['action']}")
    for row in shown["scopes"]:
        _print(f"  {_line(row)}")
        if row["kind"] != "available":
            _print(f"    action: {row['action']}")
    for entry in shown["deferred"]:
        _print(f"  {deferral_line(entry)}")
    if shown["pending_clears"]:
        _print(f"  recorded clear request(s) not applied yet (a crash came in between): "
               f"{', '.join(shown['pending_clears'])} — the Worker or the next `worker subscription clear --apply` "
               "completes them exactly as recorded")
    if not shown["scopes"] and shown["readable"]:
        _print("  no scope recorded")
    return 0


class _Nothing:  # pylint: disable=too-few-public-methods
    """A state directory that does not exist (yet): nothing recorded, and nothing is created to say so."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @staticmethod
    def get_flag(_name: str) -> None:
        """No flag."""
        return None


def worker_blockers(store: StateStore) -> list[str]:
    """Why the Worker is not quiescent for a rebuild ([] : it is): its recorded service lives (or cannot be judged), or
    a service has run here and is not paused (a restart would schedule work again). Read-only."""
    record = load_service(store)
    if record is None or not record.identity:
        return []
    found = []
    try:
        alive = ProcessIdentity.from_dict(record.identity).is_alive()
    except (KeyError, TypeError, ValueError):
        alive = True  # an identity that cannot be read: fail closed
    if alive:
        found.append(f"the Worker service (pid {record.identity.get('pid', '?')}) is running — stop it")
    if not read_control(store).get("pause"):
        found.append("the Worker is not paused — `worker pause` first")
    return found


def cmd_rebuild(args: argparse.Namespace, config: ProjectConfig) -> int:
    """An operator decision for an UNREADABLE or MISSING record, or a lost scope key (--new-key): dry run unless
    --apply (see the module docstring)."""
    if not args.reason.strip():
        raise CoordinatorError("--reason is required: a rebuild is recorded with its reason")
    store = StateStore(ensure_state_dir(_state(args, config), allowed=config.allowed_state_filesystems))
    now, interval = time.time(), config.worker.subscription_recheck_interval_seconds
    def evidence(events: Any) -> list[Any]:
        return list(run_evidence(store, events, interval_seconds=interval, now=now))
    def live(events: Any, probes: Any) -> list[str]:  # judged again under the lock, with the rest of the plan
        return worker_blockers(store) + live_runs(events, probes)
    result = rebuild(store, now=now, apply=args.apply, actor=f"operator ({getpass.getuser()})", reason=args.reason,
                     new_key=args.new_key, quiescent=args.quiescent, evidence=evidence, live=live)
    if args.json:
        _print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if not result.get("problem") else 1
    if result.get("problem"):
        _print(f"not rebuilt: {result['problem']}")
        return 1
    for label, key in (("unreadable", "unreadable"), ("scope key", "key")):
        if result.get(key):
            _print(f"{label}: {result[key]}")
    _print(f"component evidence added under the acceptance rules: {result['evidence']} bound limit(s)")
    for shown, scope in sorted(result["scopes"].items()):
        _print(f"  {shown}: {scope['state']} after the rebuild ({scope['unsettled']} unsettled limit(s), floor "
               f"{scope['floor']})")
    _print("every scope stays out of AVAILABLE until a probe or an operator clear verifies it"
           + (" (a new scope key: earlier scopes are dropped; every account probes again)" if args.new_key else ""))
    if not args.apply:
        _print("dry run — on a quiescent coordinator pass --apply --quiescent to replace it (the original is kept "
               "aside; an operator decision, recorded with its reason)")
        return 0
    kept = ", ".join(n for n in (result["aside"], result["key_aside"]) if n) or "nothing to keep"
    _print(f"rebuilt; kept aside: {kept}")
    return 0


def cmd_clear(args: argparse.Namespace, config: ProjectConfig) -> int:
    """An explicit operator clear of one scope (dry run unless --apply)."""
    if not args.reason.strip():
        raise CoordinatorError("--reason is required: an operator clear is recorded with its reason")
    store = StateStore(ensure_state_dir(_state(args, config), allowed=config.allowed_state_filesystems))
    if args.apply:
        with store.transaction():  # resolved against the authoritative record under the lock, before any write
            scope = _scope(load(store), args.scope)
            complete_clears(store, now=time.time())  # a recorded intent is the operator's decision: completed first
            result = clear(store, scope, actor=f"operator ({getpass.getuser()})", reason=args.reason,
                           now=time.time(), apply=True)
    else:
        result = clear(store, _scope(load(store), args.scope), actor=f"operator ({getpass.getuser()})",
                       reason=args.reason, now=time.time())
    if args.json:
        _print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if not result.get("problem") else 1
    if result.get("problem"):
        _print(f"{result['shown']}: not cleared: {result['problem']}")
        return 1
    _print(f"{result['shown']}: {result['state']}" + (f" until {result['until']}" if result["until"] else "")
           + f"; {result['unsettled']} unsettled observation(s); probe {result['probe'] or '-'}")
    if not args.apply:
        _print("dry run — pass --apply to settle them as cleared (an operator decision, recorded with its reason); "
               "components' own local cooldowns and recovery budgets are not changed")
        return 0
    _print(f"cleared (request {result['request']}); nothing observed before now is counted again")
    return 0


def register(commands: Any) -> None:
    """Add `worker subscription …` to the `worker` command group."""
    group = commands.add_parser("subscription", help="Issue #104: the shared Claude Code subscription availability")
    sub = group.add_subparsers(dest="subscription_command", required=True)
    status = sub.add_parser("status", help="per scope: cooling, probe, recovered, cleared (read-only)")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)
    clearing = sub.add_parser("clear", help="an operator decision: end a shared cooldown (dry run unless --apply)")
    clearing.add_argument("scope", help="the scope id, or its shown form (claude-code #1a2b3c4d)")
    clearing.add_argument("--reason", required=True)
    clearing.add_argument("--apply", action="store_true")
    clearing.add_argument("--json", action="store_true")
    clearing.set_defaults(func=cmd_clear)
    rebuilding = sub.add_parser("rebuild", help="an operator decision for an UNREADABLE or MISSING record: replay it "
                                "from the events and bound component evidence (dry run unless --apply)")
    rebuilding.add_argument("--reason", required=True)
    rebuilding.add_argument("--new-key", action="store_true", help="only when the scope key is lost and no backup "
                            "exists: a new key, every account probes again")
    rebuilding.add_argument("--apply", action="store_true")
    rebuilding.add_argument("--quiescent", action="store_true", help="with --apply: the operator's confirmation that "
                            "the Worker is paused and stopped and no foreground Coordinator, planner, reviewer, smoke "
                            "or task launch remains active")
    rebuilding.add_argument("--json", action="store_true")
    rebuilding.set_defaults(func=cmd_rebuild)
