"""W4.6.3 command: `python -m feature_coordinator github merge status FEATURE [--json]` (automerge.py).

It checks every condition of the automatic merge now, also while `github.merge.enabled` is false, and prints the
record an operator signs to authorize the merge of this Issue's PR. It changes nothing: it reads GitHub and the
remote, and fetches the base branch. There is no command that merges: the Worker service does, or a person on
GitHub. See docs_agents/coordination/github-intake.md §16."""

from __future__ import annotations

import argparse
import json
from typing import Any

from .automerge import MergeStep
from .config import ProjectConfig
from .github_commands import _emit  # pylint: disable=protected-access
from .publish_commands import _coordinator  # pylint: disable=protected-access


def cmd_status(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Every condition of the automatic merge of one feature's PR (read-only)."""
    data = MergeStep(_coordinator(args, config)).status(args.feature)
    lines = [f"{data['feature']}: Issue #{data['issue']}, PR #{data['pr'] or 'none yet'} at "
             f"{(data['head'] or '-')[:12]}",
             *(f"  {'ok  ' if row['holds'] else 'HOLD'} {row['condition']:14s} {row['why']}".rstrip()
               for row in data["conditions"]),
             "would be merged by the Worker's next merge step" if data["would_merge"] else
             "not merged automatically now" + ("" if data["enabled"] else " (github.merge.enabled is false)")]
    lines += [f"  request {r['op']}: {r['action']} {r['status']} at {r['at']} {r['detail']}".rstrip()
              for r in data["requests"]]
    if data["mismatch"]:
        lines.append(f"  MERGED RESULT DIFFERS: {data['mismatch']['reason']}")
    if not next(row["holds"] for row in data["conditions"] if row["condition"] == "authorization"):
        signing = data["authorization"]
        lines += ["", "to authorize it: check this record, set the times (at most 7 days), save it as",
                  f"  {signing['path']}", json.dumps(signing["record"], indent=2),
                  "and sign it with an operator's key:",
                  f"  ssh-keygen -Y sign -f KEY -n {signing['namespace']} {signing['path']}",
                  "deleting the file revokes it"]
    _emit(args, data, lines)
    return 0


def register(group: Any) -> None:
    """Add `github merge` to the `github` command group."""
    merge = group.add_parser("merge", help="W4.6.3: the automatic merge of an approved Issue's Draft PR into dev",
                             description=__doc__.split("\n\n", 1)[0], epilog=__doc__,
                             formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = merge.add_subparsers(dest="merge_command", required=True)
    status = commands.add_parser("status", help="every condition now, and the record to sign (read-only)")
    status.add_argument("feature")
    status.add_argument("--json", action="store_true", help="print the report as JSON")
    status.set_defaults(func=cmd_status)
