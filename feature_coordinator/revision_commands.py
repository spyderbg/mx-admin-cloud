"""W4.6.2 commands: `python -m feature_coordinator github revision …` — an operator's revisions of an approved GitHub
Issue's published Draft PR after its independent AI review (revision.py).

    github revision request FEATURE --pr N --review KEY --reason TEXT
                            [--finding I]… [--all-findings] [--feedback TEXT]… [--feedback-file FILE]… [--comment ID]…
                            [--task TASK] [--actor NAME] [--apply] [--json]
                                             ask for changes on the SAME PR: selected findings of its current review and
                                             the operator's feedback, bound to the PR, the reviewed head and one task
                                             (dry run: reads only and lists the review's findings with their numbers;
                                             --apply records the request and needs github.revision.enabled)
    github revision status [--json]          every feature's latest revision (read-only, local)
    github revision show FEATURE [--json]    one feature's revisions: what was asked and what became of it (read-only)
    github revision cancel FEATURE --reason TEXT [--actor NAME] [--apply]
                                             end the open revision (refused while its agent runs); nothing else changes

A request starts nothing by itself: the Worker service's repair step (repair.py) runs it, pushes the verified head to
the same PR (never forced), revalidates it, and a new independent review follows. Nothing here merges. A request only
reads the checkout (it may fetch the base branch) and writes the coordinator's records, so it works while the Worker
runs. See docs_agents/coordination/github-intake.md §15.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .errors import CoordinatorError
from .github_commands import _emit, _state  # pylint: disable=protected-access
from .publish_commands import _coordinator  # pylint: disable=protected-access
from .repair_record import load_repair
from .revision import MAX_FEEDBACK_CHARACTERS, Asked, cancel, phase, request, revision_rows
from .store import StateStore

_NOTE_OFF = "note: github.revision.enabled is false — no revision can be requested or started"


def _read(name: str) -> str:
    try:
        with open(Path(name), encoding="utf-8") as handle:
            return handle.read(4 * MAX_FEEDBACK_CHARACTERS)  # beyond the limit: refused by its length
    except (OSError, UnicodeDecodeError) as exc:
        raise CoordinatorError(f"cannot read the feedback file {name}: {exc}") from exc


def cmd_request(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Request a revision of a feature's Draft PR (dry run unless --apply)."""
    asked = Asked(pr=args.pr, review=args.review, reason=args.reason, findings=tuple(args.finding),
                  all_findings=args.all_findings, comments=tuple(args.comment), task=args.task, actor=args.actor,
                  feedback=(*args.feedback, *(_read(name) for name in args.feedback_file)))
    report = request(_coordinator(args, config), args.feature, asked, apply=args.apply)
    _emit(args, report.to_dict(), report.lines)
    return 0


def cmd_status(args: argparse.Namespace, config: ProjectConfig) -> int:
    """Every feature's latest revision (read-only)."""
    rows = revision_rows(StateStore(_state(args, config)), config.github.revision.max_revisions)
    lines = [f"#{r['issue']:<5} {r['feature']:24s} revision {r['revision']} ({r['used']} of {r['limit']} used)  "
             f"{r['status']}{' (open)' if r['open'] else ''}  PR #{r['pr']}  review {r['review']}  task {r['task']}  "
             f"head {r['head'][:12]}  by {r['actor']}" + (f"\n       {r['reason']}" if r["reason"] else "")
             for r in rows] or ["no revisions"]
    if not config.github.revision.enabled:
        lines.append(_NOTE_OFF)
    _emit(args, rows, lines)
    return 0


def cmd_show(args: argparse.Namespace, config: ProjectConfig) -> int:
    """One feature's revisions (read-only)."""
    record = load_repair(StateStore(_state(args, config)), args.feature)
    revisions = record.revisions() if record else []
    lines = [f"{args.feature}: {len(revisions)} revision(s)"] if revisions else [f"{args.feature}: no revisions"]
    for attempt in revisions:
        asked = attempt["revision"]
        lines += [f"  {attempt['id']}: {phase(attempt)} — PR #{attempt['pr']} at {attempt['review_head'][:12]} (review "
                  f"{attempt['review']}, {asked['outcome']}), task {attempt['task']} ({attempt['role']}), launches "
                  f"{attempt['launches']}",
                  f"    requested by {attempt['actor']} at {asked['requested_at']}: {asked['reason']}",
                  f"    request sha256 {asked['sha256']}"]
        lines += [f"    - finding [{f['severity']}] {f['file']}:{f.get('line_start') or ''} {f['title']}"
                  for f in attempt["findings"]]
        lines += [f"    - feedback from {f['source']} ({f['author']}): " + f["text"].replace("\n", "\n      ")
                  for f in asked["feedback"]]
        if attempt.get("commits"):
            lines.append(f"    commits made: {', '.join(c['sha'][:12] for c in attempt['commits'])}")
        if attempt["verified_head"]:
            lines.append(f"    verified at {attempt['verified_head'][:12]}, pushed "
                         f"{(attempt.get('pushed') or {}).get('at') or 'not yet'}, revalidation "
                         f"{attempt.get('revalidation') or '-'}")
        if attempt["reason"]:
            lines.append(f"    ended {attempt['finished_at']}: {attempt['reason']}")
    _emit(args, revisions, lines)
    return 0


def cmd_cancel(args: argparse.Namespace, config: ProjectConfig) -> int:
    """End the feature's open revision (dry run unless --apply)."""
    _emit(args, None, cancel(StateStore(_state(args, config)), args.feature, reason=args.reason, actor=args.actor,
                             apply=args.apply))
    return 0


def register(gsub: Any) -> None:
    """Add `github revision …` to the `github` command group."""
    group = gsub.add_parser("revision", help="an operator's revisions of a published Draft PR (W4.6.2)",
                            description=__doc__.split("\n\n", 1)[0], epilog=__doc__,
                            formatter_class=argparse.RawDescriptionHelpFormatter)
    rsub = group.add_subparsers(dest="revision_command", required=True)
    ask = rsub.add_parser("request", help="ask for changes on the same PR (dry run unless --apply)")
    ask.add_argument("feature")
    ask.add_argument("--pr", type=int, required=True, help="the recorded Draft PR's number")
    ask.add_argument("--review", required=True, metavar="KEY", help="its current review (`github review show`)")
    ask.add_argument("--reason", required=True, help="why (recorded; not an instruction to the agent)")
    ask.add_argument("--finding", type=int, action="append", default=[], metavar="I",
                     help="a finding of that review, by the number the dry run lists (repeatable)")
    ask.add_argument("--all-findings", action="store_true")
    ask.add_argument("--feedback", action="append", default=[], metavar="TEXT", help="the operator's own request")
    ask.add_argument("--feedback-file", action="append", default=[], metavar="FILE")
    ask.add_argument("--comment", type=int, action="append", default=[], metavar="ID",
                     help="a command author's unedited comment in the PR's conversation")
    ask.add_argument("--task", default=None, help="the task to revise (needed when the feature has several)")
    ask.add_argument("--actor", default="operator")
    ask.add_argument("--apply", action="store_true")
    ask.add_argument("--json", action="store_true")
    ask.set_defaults(func=cmd_request)
    status = rsub.add_parser("status", help="every feature's latest revision (read-only)")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)
    show = rsub.add_parser("show", help="one feature's revisions (read-only)")
    show.add_argument("feature")
    show.add_argument("--json", action="store_true")
    show.set_defaults(func=cmd_show)
    end = rsub.add_parser("cancel", help="end the open revision (dry run unless --apply)")
    end.add_argument("feature")
    end.add_argument("--reason", required=True)
    end.add_argument("--actor", default="operator")
    end.add_argument("--apply", action="store_true")
    end.set_defaults(func=cmd_cancel)
