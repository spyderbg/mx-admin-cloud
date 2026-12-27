"""W4.6.2 (Issue #67): an operator's request to REVISE an approved GitHub Issue's published Draft PR.

    python -m feature_coordinator github revision request FEATURE --pr N --review KEY --finding I … --reason TEXT
                                                          [--feedback TEXT | --feedback-file F | --comment ID] [--apply]

The independent AI review (review.py) of a Draft PR ended (PASS, PASS_WITH_NOTES, REQUEST_CHANGES or ERROR), and the
operator wants changes on the SAME PR. This module only checks and records that request; it starts no agent, pushes
nothing and changes no task. The Worker's repair step (repair.py) then runs it like a repair attempt: the task
re-opened, its agent run through the ordinary task path within the attempt's launch budget, its gates and then every
integration gate at the new head, the fast-forward push to the PR's branch, the revalidation at exactly that head, and a
new independent review.

What a request is bound to (`request_digest`; checked against fresh reads again before the task is re-opened and before
each launch, and the PR, review, approval and commits before the push): the recorded PR, the CURRENT complete review
entry and the head it reviewed (the publisher's verified head), the approved specification and plan, ONE approved task,
and the exact texts of what is asked:

  - findings the operator selects by number from that review entry. They are another model's text: data for the agent;
  - the operator's own feedback, given on the command line or in a file;
  - a comment of the PR's conversation the operator names by ID. Naming it is not enough: its author must be allowed to
    give commands (`github.command_authors` with `github.command_min_permission`, the `/worker approve` rule), GitHub's
    times must show that it was never edited (both reported, valid and equal: `_edit_problem`), and it must not be a
    comment of the coordinator itself (an AI review the coordinator posted under the shared account would otherwise
    become the operator's instructions). Its text is copied into the request: a later edit changes nothing. No other
    comment of a PR is ever read as an instruction.

Feedback never changes the approved Issue: the agent gets it as a request WITHIN the approved task, whose acceptance
criteria, role scope and grants stay as they are (repair_record.repair_brief). A change of the specification itself
needs a new approval, as before.

Bounds: one open attempt per feature (a revision or an automatic repair), at most `github.revision.max_revisions`
revisions that re-opened a task per feature, and `github.repair.max_launches_per_attempt` agent launches each. Nothing
requests a revision by itself, so a review never leads to another change without the operator (or, within its own bound,
the automatic repair of W4.8.1). Repeating a request that is already open changes nothing.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, NoReturn, Sequence

from .autonomy import epoch
from .config import MAX_REVISIONS
from .errors import CoordinatorError
from .intake import has_coordinator_marker, load_intake
from .model import Feature, FeatureState, Task, utc_now
from .redaction import sanitize
from .repair import RepairStep, abandon
from .repair_record import OPEN_STATUSES, RepairRecord, abandon_command, load_repair, request_digest
from .review import binding_digest, load_review
from .review_context import clean

_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")  # GitHub's timestamps (issues.py)
MAX_FEEDBACK_CHARACTERS = 8000   # all feedback texts of one request together
LOCK_WAIT_SECONDS = 15.0         # a publication pass or a review step holds its lock for seconds


@dataclass(frozen=True)
class Asked:  # pylint: disable=too-many-instance-attributes
    """What the operator's command names."""

    pr: int
    review: str
    reason: str
    findings: Sequence[int] = ()          # 1-based numbers in the review entry
    all_findings: bool = False
    feedback: Sequence[str] = ()          # the operator's own texts
    comments: Sequence[int] = ()          # IDs of comments of the PR's conversation
    task: str | None = None               # needed when the feature has several tasks
    actor: str = "operator"


@dataclass
class RevisionReport:
    """What `request` did (apply) or would do."""

    feature: str
    status: str = ""                      # requested | unchanged | dry-run
    attempt: str | None = None
    request: dict[str, Any] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """JSON form."""
        return {"feature": self.feature, "status": self.status, "attempt": self.attempt, "request": self.request,
                "lines": self.lines}


def _refuse(feature_id: str, reason: str) -> NoReturn:
    raise CoordinatorError(f"{feature_id}: no revision requested: {reason}")


def request(coord: Any, feature_id: str, asked: Asked, *, apply: bool) -> RevisionReport:
    """Check an operator's request against fresh reads and, with *apply*, record it (see the module docstring). A dry
    run reads only. Refused: CoordinatorError, nothing recorded."""
    config = coord.config.github.revision
    if apply and not config.enabled:
        raise CoordinatorError("github.revision.enabled is false: revisions are off until an operator enables them in "
                               "the project configuration")
    held: list[Any] = []
    try:
        for lock in ((coord.store.locks.repair(), coord.store.locks.publish(), coord.store.locks.review())
                     if apply else ()):
            held.append(lock.acquire(timeout=LOCK_WAIT_SECONDS))
        return _request(RepairStep(coord), feature_id, asked, apply)
    finally:
        for lock in reversed(held):
            lock.release()


def _request(step: RepairStep, feature_id: str, asked: Asked, apply: bool) -> RevisionReport:
    store = step.store
    try:
        feature = store.load_feature(feature_id)
    except KeyError:
        _refuse(feature_id, "no such feature")
    entry = _reviewed(store, feature, asked)
    findings = _selected(feature_id, entry, asked)
    listing = [f"  {'*' if f in findings else ' '} {n}. [{f.get('severity')}] {f.get('file')}:"
               f"{f.get('line_start') or ''} {sanitize(f.get('title'), 160)}"
               for n, f in enumerate(entry["findings"], 1)]
    report = RevisionReport(feature_id, "dry-run", lines=[
        f"{feature_id}: PR #{asked.pr} at {entry['binding']['head_sha']}, review {entry['key']}: {entry['outcome']}",
        *(["findings of this review (* selected):", *listing] if listing else ["this review has no findings"])])
    if not (findings or asked.feedback or asked.comments):
        if apply:
            _refuse(feature_id, "nothing is asked for: name findings (--finding N, --all-findings), --feedback, "
                                "--feedback-file or --comment")
        report.lines.append("nothing selected yet: --finding N … (or --all-findings), --feedback, --feedback-file, "
                            "--comment")
        return report
    task = _task(store, feature, asked.task)
    intake = load_intake(store, feature_id)
    assert intake is not None  # _reviewed
    revision = {"reason": sanitize(asked.reason, 600), "requested_at": utc_now(), "outcome": entry["outcome"],
                "issue": intake.issue_number, "spec_sha256": intake.digest,
                "approval_sha256": (intake.plan or {}).get("approval_sha256"),
                "feedback": _feedback(step.coord, feature_id, asked)}
    draft = {"pr": asked.pr, "review": entry["key"], "review_head": entry["binding"]["head_sha"], "task": task.id,
             "role": task.role, "findings": findings, "revision": revision}
    revision["sha256"] = request_digest(draft)
    report.request = draft
    record = load_repair(store, feature_id)
    if _already_open(feature_id, record, draft, report):
        return report
    used, limit = record.revisions_used() if record else 0, step.config.github.revision.max_revisions
    if used >= limit:
        _refuse(feature_id, f"{used} of {limit} revisions are used (github.revision.max_revisions, at most "
                            f"{MAX_REVISIONS}); an operator raises it, fixes the branch by hand and runs `github "
                            f"publish revalidate {feature_id}`, or merges or closes the PR")
    problem = step.revision_problem(feature, draft, fetch=apply) or step.branch_stop(feature, draft)
    if problem:
        _refuse(feature_id, problem)
    report.lines += [f"task to revise: {task.id} ({task.role}); its role scope, grants and acceptance criteria stay "
                     "as they are", *(f"feedback from {f['source']} ({f['author']}), sha256 {f['sha256'][:16]}…:\n    "
                                    + f["text"].replace("\n", "\n    ") for f in revision["feedback"]),
                     f"request sha256 {revision['sha256']}; revisions used {used} of {limit}"]
    if not apply:
        report.lines.append("dry run — nothing was recorded (pass --apply; github.revision.enabled must be true)")
        return report
    attempt = step._count(feature, entry, findings, task, used, revision=revision,  # pylint: disable=protected-access
                          actor=sanitize(asked.actor, 60))
    report.status, report.attempt = "requested", attempt["id"]
    report.lines += [f"{feature_id}: revision {attempt['number']} ({attempt['id']}) requested; the Worker's repair "
                     f"step re-opens {task.id} once the checkout is free. Publication of PR #{asked.pr} waits for it",
                     f"to cancel it: {abandon_command(attempt, feature_id)}"]
    return report


def _reviewed(store: Any, feature: Feature, asked: Asked) -> dict[str, Any]:
    """The CURRENT, complete review entry of the recorded PR's verified head that the operator names, intact."""
    cand, review = feature.pull_request, load_review(store, feature.id)
    if load_intake(store, feature.id) is None:
        _refuse(feature.id, "it is not an approved GitHub Issue's feature")
    if feature.state is not FeatureState.REVIEW or cand is None or not cand.number:
        _refuse(feature.id, f"the feature is {feature.state.value} without a published Draft PR in review")
    if cand.number != asked.pr:
        _refuse(feature.id, f"its recorded PR is #{cand.number}, not #{asked.pr}")
    entry = review.entry(review.current) if review else None
    if entry is None or entry["key"] != asked.review:
        _refuse(feature.id, f"{asked.review} is not its current review ({entry['key'] if entry else 'none'})")
    if entry["status"] != "complete":
        _refuse(feature.id, f"review {entry['key']} is {entry['status']}, not complete")
    binding = entry["binding"]
    if (binding["pr"], binding["head_sha"]) != (cand.number, cand.head_sha):
        _refuse(feature.id, f"review {entry['key']} is of {binding['head_sha'][:12]}, not of the verified head "
                            f"{cand.head_sha[:12]}")
    if binding_digest(binding) != entry["binding_sha256"]:
        _refuse(feature.id, f"the stored binding of review {entry['key']} does not match its digest")
    return entry


def _selected(feature_id: str, entry: Mapping[str, Any], asked: Asked) -> list[dict[str, Any]]:
    findings = list(entry["findings"])
    unknown = sorted(n for n in set(asked.findings) if not 1 <= n <= len(findings))
    if unknown:
        _refuse(feature_id, f"review {entry['key']} has no finding {unknown} (it has {len(findings)})")
    return findings if asked.all_findings else [f for n, f in enumerate(findings, 1) if n in asked.findings]


def _task(store: Any, feature: Feature, name: str | None) -> Task:
    """The one task to revise: the feature's only one, or the one the operator names (never guessed)."""
    tasks = store.load_tasks(feature)
    if name is None and len(tasks) != 1:
        _refuse(feature.id, "it has several tasks; name the one to revise with --task: "
                            + ", ".join(f"{t.id} ({t.role})" for t in tasks.values()))
    if name is not None and name not in tasks:
        _refuse(feature.id, f"it has no task {name!r} ({', '.join(tasks)})")
    return next(iter(tasks.values())) if name is None else tasks[name]


def _feedback(coord: Any, feature_id: str, asked: Asked) -> list[dict[str, Any]]:
    """The feedback texts exactly as the agent will get them (control characters and credentials removed)."""
    items = [{"source": "operator", "author": sanitize(asked.actor, 60), "url": "", "text": text}
             for text in asked.feedback]
    if asked.comments:
        found = {c.id: c for c in coord.sync.client.list_comments(asked.pr)}
        for comment_id in dict.fromkeys(asked.comments):
            comment = found.get(comment_id)
            if comment is None:
                _refuse(feature_id, f"PR #{asked.pr}'s conversation has no comment {comment_id}")
            if has_coordinator_marker(comment.body):
                _refuse(feature_id, f"comment {comment_id} was posted by the coordinator (an AI review?), not by a "
                                    "person: select a review's findings with --finding")
            unauthorized = coord.sync.authorize(comment)
            if unauthorized:
                _refuse(feature_id, f"comment {comment_id} is not authorized input: {unauthorized}")
            edited = _edit_problem(comment)
            if edited:
                _refuse(feature_id, f"comment {comment_id} {edited}; post a new one, or give the text with --feedback")
            items.append({"source": f"comment {comment_id}", "author": comment.author, "url": comment.url,
                          "text": comment.body})
    for item in items:
        item["text"] = clean(item["text"].replace("\r\n", "\n"))[0].strip()
        if not item["text"]:
            _refuse(feature_id, f"the feedback from {item['source']} is empty")
        item["sha256"] = request_text_digest(item["text"])
    total = sum(len(i["text"]) for i in items)
    if total > MAX_FEEDBACK_CHARACTERS:
        _refuse(feature_id, f"the feedback has {total} characters; at most {MAX_FEEDBACK_CHARACTERS} are accepted")
    return items


def _edit_problem(comment: Any) -> str:
    """Why *comment* is not shown to be unedited ('' : it is). Positive evidence only: GitHub reports both times, both
    are valid, and they are equal; a missing or malformed time proves nothing, so it is refused."""
    times = (comment.created_at, comment.updated_at)
    if not all(isinstance(t, str) and _TIME_RE.fullmatch(t) and epoch(t) is not None for t in times):
        return f"cannot be shown to be unedited (created {times[0]!r}, updated {times[1]!r})"
    return "" if times[0] == times[1] else f"was edited after it was posted ({times[1]})"


def request_text_digest(text: str) -> str:
    """SHA-256 of one feedback text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _already_open(feature_id: str, record: RepairRecord | None, draft: Mapping[str, Any],
                  report: RevisionReport) -> bool:
    """True when exactly this request is open already (a replay: nothing changes); another open attempt refuses."""
    attempt = record.open_attempt() if record else None
    if attempt is None:
        return False
    if (attempt.get("revision") or {}).get("sha256") != draft["revision"]["sha256"]:
        kind = "revision" if attempt.get("revision") else "automatic repair attempt"
        _refuse(feature_id, f"{kind} {attempt['number']} of PR #{attempt['pr']} is still open ({attempt['status']}); "
                            "one at a time")
    report.status, report.attempt = "unchanged", attempt["id"]
    report.lines.append(f"{feature_id}: exactly this request is already open as revision {attempt['number']} "
                        f"({attempt['id']}); nothing changed")
    return True


def cancel(store: Any, feature_id: str, *, reason: str, actor: str, apply: bool) -> list[str]:
    """End the feature's open revision (repair.abandon: refused while its agent runs; nothing else changes)."""
    lines = abandon(store, feature_id, reason=reason, actor=actor, apply=apply, revision_only=True)
    if apply:
        lines.append(f"{feature_id}: request a new revision to continue; the PR, its branch and every record are kept")
    return lines


def phase(attempt: Mapping[str, Any]) -> str:
    """The attempt's status for people: `requested` until its task was re-opened."""
    return "requested" if attempt["status"] in OPEN_STATUSES and not attempt.get("reopened_at") else attempt["status"]


def revision_rows(store: Any, limit: int) -> list[dict[str, Any]]:
    """Each feature's revisions, the latest shown (read-only, local)."""
    rows = []
    for raw in store.list_records("repair"):
        record = RepairRecord.from_dict(raw)
        if record.revisions():
            last = record.revisions()[-1]
            rows.append({"feature": record.id, "issue": record.issue_number, "revision": last["number"],
                         "attempt": last["id"], "status": phase(last), "open": last["status"] in OPEN_STATUSES,
                         "pr": last["pr"], "review": last["review"], "task": last["task"], "actor": last["actor"],
                         "head": last["verified_head"] or last["review_head"], "launches": last["launches"],
                         "reason": last["reason"], "used": record.revisions_used(), "limit": limit})
    return sorted(rows, key=lambda r: r["issue"])
