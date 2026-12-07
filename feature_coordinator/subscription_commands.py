"""Issue #104 (B2, B5): the operator's view, explicit clear and rebuild of the shared subscription availability.

    python -m feature_coordinator worker subscription status [--json]
    python -m feature_coordinator worker subscription clear SCOPE --reason TEXT [--apply] [--json]
    python -m feature_coordinator worker subscription rebuild --reason TEXT [--apply] [--json]

`status` is read-only: it never creates the state, the key or the record. B5: per scope (redacted) its state and what
it means (cooling, probe due, probing, a probe not settled or abandoned, a probe no process can be found for), the
observation it ends with, the next eligible covered launch, the probe and its holder, what is deferred now, pending
clears, an unreadable record — and the operator action of each (subscription_report.shared_view). `rebuild` is the
action for an UNREADABLE record only (subscription_ledger.rebuild: a DRY RUN unless --apply; the record moves aside and
is replayed from events.jsonl; every scope stays out of AVAILABLE until a probe or a clear verifies it).

`clear` is a DRY RUN unless --apply; it needs a reason and is recorded with its actor. It settles every observation of SCOPE recorded so far as `cleared`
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

from .config import ProjectConfig
from .errors import CoordinatorError
from .statedir import ensure_state_dir, resolve_state_dir
from .store import StateStore
from .subscription_ledger import clear, complete_clears, load, rebuild
from .subscription_report import deferral_line, scope_line, shared_view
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


def cmd_rebuild(args: argparse.Namespace, config: ProjectConfig) -> int:
    """B5: an operator decision for an UNREADABLE record (dry run unless --apply; see the module docstring)."""
    if not args.reason.strip():
        raise CoordinatorError("--reason is required: a rebuild is recorded with its reason")
    store = StateStore(ensure_state_dir(_state(args, config), allowed=config.allowed_state_filesystems))
    result = rebuild(store, [], now=time.time(), apply=args.apply,
                     actor=f"operator ({getpass.getuser()})", reason=args.reason)
    if args.json:
        _print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if not result.get("problem") else 1
    if result.get("problem"):
        _print(f"nothing to rebuild: {result['problem']}")
        return 1
    _print(f"unreadable: {result['unreadable']}")
    for shown, scope in sorted(result["scopes"].items()):
        _print(f"  {shown}: {scope['state']} after the rebuild ({scope['unsettled']} unsettled limit(s), floor "
               f"{scope['floor']})")
    _print("every scope stays out of AVAILABLE until a probe or an operator clear verifies it")
    if not args.apply:
        _print("dry run — pass --apply to move the record aside and replace it (an operator decision, recorded with "
               "its reason)")
        return 0
    _print(f"rebuilt; the unreadable record was kept as {result['aside']}")
    return 0


def cmd_clear(args: argparse.Namespace, config: ProjectConfig) -> int:
    """An explicit operator clear of one scope (dry run unless --apply)."""
    if not args.reason.strip():
        raise CoordinatorError("--reason is required: an operator clear is recorded with its reason")
    store = StateStore(ensure_state_dir(_state(args, config), allowed=config.allowed_state_filesystems))
    scope = _scope(load(store), args.scope)  # B6: exactly one scope, resolved before anything is written
    if args.apply:
        complete_clears(store, now=time.time())  # a recorded intent is the operator's decision: completed first
    result = clear(store, scope, actor=f"operator ({getpass.getuser()})", reason=args.reason, now=time.time(),
                   apply=args.apply)
    if args.json:
        _print(json.dumps(result, indent=2, sort_keys=True))
        return 0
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
    rebuilding = sub.add_parser("rebuild", help="an operator decision for an UNREADABLE record: replay it from the "
                                "events (dry run unless --apply)")
    rebuilding.add_argument("--reason", required=True)
    rebuilding.add_argument("--apply", action="store_true")
    rebuilding.add_argument("--json", action="store_true")
    rebuilding.set_defaults(func=cmd_rebuild)
