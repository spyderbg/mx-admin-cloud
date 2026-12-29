"""W4.6.3 (Issue #53): the automatic merge of an approved GitHub Issue's Draft PR into `dev`.

When `github.merge.enabled` (off by default), the Worker service runs this step after its repair step, at most every
`github.merge.poll_interval_seconds`, never while paused. It adds no review, no gate and no second completion: it reads
the evidence the other steps recorded, asks GitHub for ONE merge, and publish.py detects, verifies and completes that
merge exactly like a person's. Whenever a condition does not hold the PR waits for a person, as without this step.

A merge needs ALL of these, each read again at that moment (`CONDITIONS`, in this order):

  state          the feature is in review with its recorded PR into `dev` (a constant), every task verified, nothing
                 claimed, launched, held or being repaired or revised, publication not stopped; and no repair or
                 revision of this very head ended without a new head (somebody wanted a change that never came)
  worker         the Worker is not paused or being stopped
  review         the CURRENT AI review is complete, published and bound to exactly this PR head (`review_evidence`),
                 PASS or PASS_WITH_NOTES, without a blocking finding and without ANY limitation the reviewer reported
                 (its ordinary scope is not one: review_context.py), by a model of another family than every
                 implementing agent (or another provider)
  gates          every integration gate and every task's required gates passed in the coordinator's own sandbox at
                 exactly this head (`revalidation_gates`); a missing one blocks
  authorization  the operator's signed record for this Issue (below)
  paths          no changed path needs a person: protected, approval-required (whatever was granted), or not owned
                 by the feature's roles
  content        the reviewer saw everything: its input, built again now, has no coordinator note (withheld or
                 redacted content, binary files, a diff hidden by a Git attribute), and its diff is the one that was
                 reviewed (`diff_sha256`): what Git shows of one head also depends on the checkout's attributes and
                 configuration
  comments       nobody but the coordinator commented on or reviewed the PR on GitHub: a comment is the simplest
                 brake
  candidate      the PR, read again, is still the publisher's verified, open candidate, and the review's whole
                 binding (head, merge base, approved specification and plan, reviewer) re-derived now is unchanged
                 (`ReviewRunner.recheck`)
  github         GitHub reports the PR as mergeable, every configured check succeeded, and no other check failed or
                 runs
  base           `dev` on the remote is still the commit the feature started from: the merge then has exactly the
                 tree that was tested and reviewed. A `dev` that moved is never merged into automatically

Then: a draft is marked ready (GitHub merges no draft) and ALL conditions are checked again; the request is recorded
(write-ahead, automerge_record.py) and sent once, a merge commit pinned to the head SHA. Directly before the request
what somebody else can change at any time is read once more (`LAST`): the Issue's approval, the comments, the checks,
`dev`, the authorization and the pause; the very last read is the client's own, of the PR.

The authorization is one JSON record per Issue, `<github.merge.authorizations>/issue-<N>.json`, signed by an operator:

    {"kind": "w46-merge-authorization", "version": 1, "repository": "owner/name", "base": "dev", "issue": 88,
     "spec_sha256": "<the approved Issue text>", "approval_sha256": "<the approved plan, or null>",
     "operator": "<github login>", "issued_at": "2026-12-28T09:00:00Z", "expires_at": "2026-12-30T09:00:00Z"}

    ssh-keygen -Y sign -f ~/.ssh/<key> -n mx-admin-cloud-feature-merge@feature-coordinator issue-88.json

It can be signed once the Issue is approved, before a PR exists; it lives at most seven days; `github merge status
FEATURE` prints the text. The signature check, the allowed-signers file and the operators are those of W4.7
(integration_approval), in a namespace of its own. Nothing on GitHub is ever read as an authorization. Deleting the
record (or the operator or their key) revokes it: every check reads it again, and it is never copied into the
coordinator's state.

Recovery. Each step reads the PR first: a merge whose answer was lost is found merged and publish.py completes it; a
PR that is still open must meet every condition again before another request. GitHub merges a PR once and only at
the pinned head, so a repeated request cannot merge twice or merge something else. At most MAX_REQUESTS merge
requests per head; then an operator decides.

What this cannot guarantee (github-intake.md §16.6). The last reads make the window between a check and GitHub's merge
small, they do not close it: a comment, a withdrawn approval or a failing check that arrives after its last read is not
seen. GitHub's merge request names the head but neither the base commit nor the base branch: a `dev` that moves, or a PR
retargeted, between the last read and GitHub's merge is not prevented without a branch rule on GitHub; publish.py
detects it afterwards and stops for an operator. And with the shared GitHub login the signature binds the Worker, not an
agent: a process of the operator's account can reach that login and merge without this module. Hence supervised trials
only, until the identity is separate, isolated from the agents, and `dev` is protected.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .automerge_record import MergeRecord, load_merge
from .autonomy import NEEDS_ATTENTION, WAITING, read_control
from .config import AUTOMATIC_MERGE_BASE
from .errors import CoordinatorError, EvidenceError, GitHubUncertainWriteError, LockBusyError, SimulatedCrash
from .intake import IntakeRecord, load_intake
from .integration_approval import MAX_LIFETIME, ApprovalRefused, SshSignatureVerifier, now_utc, read_record_files
from .integration_approval import time_problems
from .integration_merge_github import check_observations, evaluate_checks, pull_merge_state
from .integration_schema import IntegrationError, parse_record_time
from .issues import parse_op
from .model import Feature, FeatureState, PullRequestCandidate, Task, TaskState, utc_now
from .providers import model_family
from .publish import revalidation_gates
from .redaction import sanitize
from .repair_record import attempt_label, load_repair
from .review import ReviewRunner, review_evidence
from .review_context import build_context, changed_entries, independence
from .review_result import BLOCKING

AUTHORIZATION_KIND = "w46-merge-authorization"
AUTHORIZATION_VERSION = 1
AUTHORIZATION_NAMESPACE = "mx-admin-cloud-feature-merge@feature-coordinator"  # ssh-keygen -Y sign -n …
ACCEPTED_OUTCOMES = ("PASS", "PASS_WITH_NOTES")
MERGEABLE_STATES = ("clean", "has_hooks")
MAX_REQUESTS = 3  # requests of one kind per head: then an operator decides
CONDITIONS = ("state", "worker", "review", "gates", "authorization", "paths", "content", "comments", "candidate",
              "github", "base")
# once more, directly before the client's own last read of the PR and the request (`approval`: a part of `candidate`)
LAST = ("approval", "comments", "github", "base", "authorization", "worker")
_AUTHORIZATION_KEYS = frozenset({"kind", "version", "repository", "base", "issue", "spec_sha256", "approval_sha256",
                                 "operator", "issued_at", "expires_at"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


# -- the operator's signed authorization of one Issue ---------------------------------------------------------------

def authorization_path(config: Any, record: IntakeRecord) -> Path:
    """Where the operator puts the signed record of *record*'s Issue (its signature: the same name with `.sig`)."""
    return Path(config.github.merge.authorizations) / f"issue-{record.issue_number}.json"


def expected_authorization(config: Any, record: IntakeRecord) -> dict[str, Any]:
    """What a merge authorization of this approved Issue must say (without the operator and the time window)."""
    return {"kind": AUTHORIZATION_KIND, "version": AUTHORIZATION_VERSION, "repository": config.github.repository,
            "base": AUTOMATIC_MERGE_BASE, "issue": record.issue_number, "spec_sha256": record.digest,
            "approval_sha256": (record.plan or {}).get("approval_sha256") if record.planned else None}


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _value in pairs}) != len(pairs):
        raise ValueError("a key occurs twice")
    return dict(pairs)


def parse_authorization(text: str) -> dict[str, Any]:
    """The record exactly as signed: one JSON object with exactly the known fields, each of its type."""
    try:
        data = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise ApprovalRefused(f"it is not valid JSON ({sanitize(exc, 120)})") from exc
    if not isinstance(data, dict) or set(data) != _AUTHORIZATION_KEYS:
        found = sorted(set(data) ^ _AUTHORIZATION_KEYS) if isinstance(data, dict) else type(data).__name__
        raise ApprovalRefused(f"it must have exactly the fields {sorted(_AUTHORIZATION_KEYS)} (differs in {found})")
    digests = [data["spec_sha256"], *([] if data["approval_sha256"] is None else [data["approval_sha256"]])]
    if any(isinstance(data[key], bool) or not isinstance(data[key], int) for key in ("version", "issue")) \
            or not all(isinstance(data[key], str) for key in ("kind", "repository", "base", "operator")) \
            or not all(isinstance(value, str) and _SHA256_RE.fullmatch(value) for value in digests):
        raise ApprovalRefused("a field has the wrong type")
    try:
        if parse_record_time(data["expires_at"], "expires_at") <= parse_record_time(data["issued_at"], "issued_at"):
            raise ApprovalRefused("expires_at must be later than issued_at")
    except ApprovalRefused:
        raise
    except IntegrationError as exc:
        raise ApprovalRefused(str(exc)) from exc
    return data


def verify_authorization(config: Any, root: Path, record: IntakeRecord,
                         clock: Callable[[], datetime] = now_utc) -> dict[str, Any]:
    """The operator's authorization to merge this Issue's PR, read and verified NOW; ApprovalRefused when there is none
    that is valid. The returned facts name who signed it, with which key, and the record's SHA-256."""
    path = authorization_path(config, record)
    if os.path.realpath(path).startswith(os.path.realpath(root).rstrip("/") + "/"):
        raise ApprovalRefused(f"{path} is inside the repository checkout; keep the records outside every checkout")
    if not path.exists():
        raise ApprovalRefused(f"no signed merge authorization for Issue #{record.issue_number} ({path})")
    text, signature = read_record_files(path, None)
    data = parse_authorization(text)
    problems = [f"its {key} is {data[key]!r}, not {value!r}" for key, value in expected_authorization(
        config, record).items() if data[key] != value]
    if data["operator"].lower() not in {login.lower() for login in config.github.integration.operators}:
        problems.append(f"{sanitize(data['operator'], 60)} is not in github.integration.operators")
    if problems:
        raise ApprovalRefused("; ".join(problems))
    verifier = SshSignatureVerifier(config.github.integration.allowed_signers, repo_root=root,
                                    namespace=AUTHORIZATION_NAMESPACE)
    key = verifier.verify(text.encode("utf-8"), signature, data["operator"])
    late = time_problems(data, clock())  # after the (slow) signature check
    if late:
        raise ApprovalRefused("; ".join(late))
    return {"operator": data["operator"], "key": key, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "expires_at": data["expires_at"]}


def authorization_draft(config: Any, record: IntakeRecord, now: datetime, *, hours: int = 48) -> dict[str, Any]:
    """The record an operator can sign for this Issue: the first configured operator, valid from *now* for *hours*."""
    def stamp(when: datetime) -> str:
        return when.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {**expected_authorization(config, record), "operator": next(iter(config.github.integration.operators), ""),
            "issued_at": stamp(now), "expires_at": stamp(now + min(timedelta(hours=hours), MAX_LIFETIME))}


# -- the step -------------------------------------------------------------------------------------------------------

@dataclass
class MergeReport:
    """What one step did, and what the PRs it looked at wait for."""

    events: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    attention: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        """The service's log lines. What a PR waits for is the service's state, not a line at every step."""
        return [*self.events, *(f"NEEDS ATTENTION: {a}" for a in self.attention),
                *(f"deferred: {d}" for d in self.deferred)]

    def service_state(self) -> tuple[str, str] | None:
        """The Worker service's idle state."""
        if self.attention:
            return NEEDS_ATTENTION, "automatic merge: " + "; ".join(self.attention)
        return (WAITING, "automatic merge: " + "; ".join(self.waiting)) if self.waiting else None


@dataclass
class _Facts:  # pylint: disable=too-many-instance-attributes
    """One feature as recorded now, and what the conditions found out on the way."""

    feature: Feature
    record: IntakeRecord
    cand: PullRequestCandidate | None
    tasks: dict[str, Task]
    entry: dict[str, Any] | None
    draft: bool = False
    authorization: dict[str, Any] = field(default_factory=dict)

    @property
    def pr(self) -> PullRequestCandidate:
        """The recorded PR (the `state` condition holds)."""
        if self.cand is None or self.cand.number is None:
            raise CoordinatorError("no pull request is recorded yet")
        return self.cand

    @property
    def review(self) -> dict[str, Any]:
        """The current review evidence of exactly the PR's head."""
        if self.entry is None:
            raise CoordinatorError("no current, published AI review of exactly the PR's head")
        return self.entry


class MergeStep:
    """One pass over the approved Issues' features in review (see the module docstring)."""

    def __init__(self, coord: Any, *, faults: Iterable[str] = (), clock: Callable[[], datetime] = now_utc) -> None:
        self.coord, self.store, self.config, self.git = coord, coord.store, coord.config, coord.git
        self.cfg = coord.config.github.merge
        self.client = coord.sync.client
        self.reviews = ReviewRunner(coord)  # its re-check of a review's binding only; it runs no review here
        self.faults = set(faults)
        self.clock = clock

    def _fault(self, name: str) -> None:
        if name in self.faults:
            self.faults.discard(name)
            raise SimulatedCrash(name)

    def poll(self, *, apply: bool = True) -> MergeReport:
        """One step. It holds the repair, publication and review locks: no request for a revision, no publication pass
        and no review run changes what it judges."""
        report = MergeReport()
        if not apply or not self.cfg.enabled:
            return report
        held: list[Any] = []
        try:
            for lock in (self.store.locks.repair(), self.store.locks.publish(), self.store.locks.review()):
                held.append(lock.acquire())
            for feature in self.store.list_features():
                if feature.state is not FeatureState.REVIEW or load_intake(self.store, feature.id) is None:
                    continue
                try:
                    self._advance(feature.id, report)
                except CoordinatorError as exc:  # GitHub, the remote or a lock unavailable: nothing is assumed
                    report.deferred.append(f"{feature.id}: {type(exc).__name__}: {sanitize(exc, 300)}")
        except LockBusyError:
            report.deferred.append("a publication pass, a review or a repair is in progress; the step runs again later")
        finally:
            for lock in reversed(held):
                lock.release()
        return report

    def _advance(self, feature_id: str, report: MergeReport) -> None:
        facts = self._facts(feature_id)
        pr, head = (facts.cand.number or 0, facts.cand.head_sha) if facts.cand else (0, "")
        record = load_merge(self.store, feature_id)
        merges = record.of_head("merge", pr, head) if record else []
        if merges and merges[-1]["status"] == "done":
            report.waiting.append(f"{feature_id}: PR #{pr} is merged as {merges[-1]['merge'][:12]}; publication "
                                  "verifies it")
            return
        for action in ("ready", "merge"):
            sent = record.of_head(action, pr, head) if record else []
            if len(sent) >= MAX_REQUESTS and self.client.get_pull_request(pr).state == "open":
                report.attention.append(f"{feature_id}: {len(sent)} `{action}` requests for PR #{pr} at {head[:12]} "
                                        f"did not succeed (last: {sent[-1]['detail'] or sent[-1]['status']}); it is "
                                        "not tried again: a person merges it")
                return
        for again in (False, True):  # a draft is marked ready first, then everything is checked again
            name, problem = self._decide(facts)
            if problem:
                report.waiting.append(f"{feature_id}: PR #{pr or '?'} is not merged automatically: {name}: {problem}")
                return
            if not facts.draft:
                self._merge(facts, report)
                return
            if not again and any(r["status"] == "done" for r in (record.of_head("ready", pr, head) if record else [])):
                report.waiting.append(f"{feature_id}: PR #{pr} is not merged automatically: somebody turned it back "
                                      "into a draft after it was marked ready")
                return
            if again or not self._ready(facts, report):
                break
            facts = self._facts(feature_id)
        report.waiting.append(f"{feature_id}: PR #{pr} is still a draft on GitHub; the next step checks again")

    def _facts(self, feature_id: str) -> _Facts:
        feature, record = self.store.load_feature(feature_id), load_intake(self.store, feature_id)
        if record is None:
            raise CoordinatorError(f"{feature_id} is not an approved GitHub Issue's feature: it is never merged "
                                   "automatically")
        cand = feature.pull_request
        entry = review_evidence(self.store, feature_id, cand.number, cand.head_sha) if cand and cand.number else None
        return _Facts(feature, record, cand, self.store.load_tasks(feature), entry)

    def _decide(self, facts: _Facts, names: Iterable[str] = CONDITIONS) -> tuple[str, str]:
        """(condition, why it does not hold) of the first one that does not; ('', ''): all hold."""
        for name in names:
            problem = getattr(self, f"_{name}")(facts)
            if problem:
                return name, sanitize(problem, 600)
        return "", ""

    # -- the conditions: '' or why it does not hold; an unreadable fact raises (nothing is merged) --------------------

    def _state(self, facts: _Facts) -> str:  # pylint: disable=too-many-return-statements
        feature, cand = facts.feature, facts.cand
        if feature.state is not FeatureState.REVIEW or cand is None or not cand.number:
            return f"the feature is {feature.state.value} without a recorded pull request"
        if not feature.base_branch == cand.base == AUTOMATIC_MERGE_BASE:
            return f"it targets {cand.base!r}: only {AUTOMATIC_MERGE_BASE!r} is ever merged into automatically"
        if cand.attention or cand.pending_create:
            return f"publication is stopped: {(cand.attention or {}).get('reason', 'a PR creation is unfinished')}"
        pending = sorted(t.id for t in facts.tasks.values() if t.state is not TaskState.VERIFIED)
        if pending or not facts.tasks:
            return f"tasks that are not verified: {pending}"
        schedules = {t: self.store.load_record("scheduling", t) or {} for t in facts.tasks}
        busy = sorted(self.store.list_claims()) + sorted(t for t, s in schedules.items() if s.get("in_flight"))
        held = sorted(t for t, s in schedules.items() if s.get("attention"))
        if busy or held:
            return f"claims or launches are active: {busy}" if busy else f"tasks held for an operator: {held}"
        repairs = load_repair(self.store, feature.id)
        for attempt in repairs.attempts if repairs else []:
            if repairs is not None and attempt is repairs.open_attempt():
                return f"{attempt_label(attempt)} is in progress"
            if (attempt["pr"], attempt["review_head"]) == (cand.number, cand.head_sha):
                return (f"{attempt_label(attempt)} of this head ended ({attempt['status']}) without a new one: a "
                        "requested change was not made")
        return ""

    def _worker(self, _facts: _Facts) -> str:
        control = read_control(self.store)
        return "the Worker is paused or being stopped" if control.get("pause") or control.get("stop") else ""

    def _review(self, facts: _Facts) -> str:
        if facts.entry is None:
            return "there is no current, published AI review of exactly this head"
        entry = facts.entry
        if entry["outcome"] not in ACCEPTED_OUTCOMES:
            return f"the AI review's outcome is {entry['outcome']}"
        if any(f.get("severity") in BLOCKING for f in entry["findings"]):
            return "the AI review has blocking findings"
        if entry.get("limitations") != []:  # whatever they say: no text is ever judged here
            return (f"the AI review is incomplete: it reports {len(entry.get('limitations') or [])} limitation(s) "
                    f"(`github review show {facts.feature.id}`)")
        return self._independence(facts, entry)

    def _independence(self, facts: _Facts, entry: Mapping[str, Any]) -> str:
        """The reviewer is another provider, or a model of another family, than every implementing agent: as
        configured now, as assessed at the review, and as each launch of the Worker recorded it."""
        levels = (independence(self.config, list(facts.tasks.values())), entry.get("independence"))
        reviewer = entry["binding"]["reviewer"]
        if not all(level in ("provider", "model") for level in levels):
            return f"the reviewer ({reviewer['provider']} / {reviewer['model']}) is not independent of the implementer"
        ran = {(e.get("agent"), e.get("model")) for e in self.store.events()
               if e.get("kind") == "worker-agent-started" and e.get("task") in facts.tasks}
        ran |= {(self.config.provider_for(t.role).name, self.config.model_for(t.role)) for t in facts.tasks.values()}
        own = set(model_family(str(reviewer["model"])))
        for agent, model in sorted(ran, key=str):
            profile = self.config.providers.get(str(agent))
            if profile is not None and profile.kind.value != reviewer["kind"]:
                continue
            families = set(model_family(str(model or "")))
            if not own or not families or own & families:
                return (f"the reviewer's model ({reviewer['model']}) is not known to differ from the implementer's "
                        f"({agent} / {model or 'CLI default'})")
        return ""

    def _gates(self, facts: _Facts) -> str:
        required = revalidation_gates(facts.feature, facts.record, facts.tasks)
        if facts.feature.integration_evidence is None:
            return "no gate evidence is recorded"
        try:
            facts.feature.integration_evidence.require(required, facts.pr.head_sha)
        except EvidenceError as exc:
            return str(exc)
        return ""

    def _authorization(self, facts: _Facts) -> str:
        try:
            facts.authorization = verify_authorization(self.config, self.coord.root, facts.record, self.clock)
        except ApprovalRefused as exc:
            return str(exc)
        return ""

    def _paths(self, facts: _Facts) -> str:
        entries = changed_entries(self.coord.root, facts.feature.base_sha, facts.pr.head_sha)
        paths = sorted({p for e in entries for p in (e.path, e.source) if p})
        roles = {t.role for t in facts.tasks.values()}  # without grants: a granted path still needs a person here
        refused = [p for p in paths if not any(self.coord.policy.check(r, p).allowed for r in roles)]
        return f"changed path(s) that need a person's approval: {refused[:10]}" if refused else ""

    def _content(self, facts: _Facts) -> str:
        entry = facts.review
        context = build_context(self.config, self.coord.root, feature=facts.feature, record=facts.record,
                                tasks=list(facts.tasks.values()), binding=entry["binding"])
        notes = [*entry["coordinator_notes"], *context.notes, *([context.problem] if context.problem else [])]
        unseen = sorted(p for p, f in context.files.items() if f.lines is None)
        if unseen:
            notes.append(f"no content of these files was shown: {unseen[:10]}")
        reviewed, now = str(entry.get("diff_sha256") or ""), context.diff_sha256
        if not reviewed or reviewed != now:
            notes.append(f"the diff it was given (sha256 {reviewed[:12] or 'not recorded'}) is not the one this head "
                         f"shows now ({now[:12] or 'none'})")
        return f"the reviewer did not see everything: {'; '.join(dict.fromkeys(notes))}" if notes else ""

    def _comments(self, facts: _Facts) -> str:
        number, own = facts.pr.number, (self.coord.sync.viewer(), self.config.github.coordinator_id)
        others = [c.author for c in self.client.list_comments(number)
                  if (c.author, (parse_op(c.body) or ("",))[0]) != own]
        others += self.client.list_pull_request_reviews(number)
        return f"someone commented on or reviewed PR #{number} ({', '.join(sorted(set(others)))})" if others else ""

    def _candidate(self, facts: _Facts) -> str:
        return "; ".join(self.reviews.recheck(facts.feature.id, facts.review))

    def _approval(self, facts: _Facts) -> str:
        withdrawn = self.reviews.withdrawn(facts.record)
        return f"the Issue's approval no longer holds: {withdrawn}" if withdrawn else ""

    def _github(self, facts: _Facts) -> str:
        repository, number, head = self.config.github.repository, facts.pr.number, facts.pr.head_sha
        state = pull_merge_state(self.client, repository, int(number or 0))
        facts.draft = state.draft
        if state.draft:  # GitHub judges a draft's mergeability only after it is ready; a conflict shows already
            problem = "GitHub reports the PR as not mergeable" if state.mergeable is False else ""
        else:
            status, why = state.problem()
            problem = "" if status == "ok" else why
            if not problem and state.mergeable_state not in MERGEABLE_STATES:
                problem = f"GitHub reports the PR's state as {state.mergeable_state!r}"
        if problem:
            return problem
        observed = check_observations(self.client, repository, head, max_pages=self.config.github.max_pages)
        names = sorted({*self.cfg.required_checks, *(o.name for o in observed)})
        bad = [f"{c['name']}: {c['status']} ({c['detail']})" for c in evaluate_checks(names, observed)
               if names and c["status"] != "pass"]
        newest = {(o.name, o.source): o for o in sorted(observed, key=lambda o: o.ident)}
        bad += [f"{o.name}: {o.conclusion} is not a success" for o in newest.values() if o.source == "check-run"
                and o.name in self.cfg.required_checks and o.conclusion in ("skipped", "neutral")]
        return "checks on the PR head: " + "; ".join(bad) if bad else ""

    def _base(self, facts: _Facts) -> str:
        tip = self.git.remote_head(AUTOMATIC_MERGE_BASE, timeout=self.config.github.publish.git_timeout_seconds)
        if tip == facts.feature.base_sha:
            return ""
        return (f"{AUTOMATIC_MERGE_BASE} is at {(tip or 'nothing')[:12]}, not at {facts.feature.base_sha[:12]} where "
                "the feature started: the result of a merge was neither tested nor reviewed")

    # -- the two requests ---------------------------------------------------------------------------------------------

    def _begin(self, facts: _Facts, action: str) -> str:
        """Write-ahead: the request is recorded (and counted) before it is sent."""
        op, now = f"m{secrets.token_hex(6)}", utc_now()
        entry = {"op": op, "action": action, "status": "sent", "pr": facts.pr.number, "head_sha": facts.pr.head_sha,
                 "base_sha": facts.feature.base_sha, "review": facts.review["key"],
                 "authorization": dict(facts.authorization), "at": now, "merge": None, "detail": "", "ended_at": ""}
        with self.store.transaction():
            record = load_merge(self.store, facts.feature.id) or MergeRecord(facts.feature.id,
                                                                             facts.record.issue_number)
            record.requests.append(entry)
            record.updated_at = now
            self.store.save_record("merge", record)
            self.store.append_event(f"automatic-merge-{action}-requested", feature=facts.feature.id, op=op,
                                    pr=facts.pr.number, head=facts.pr.head_sha, base=facts.feature.base_sha,
                                    authorization=facts.authorization["sha256"],
                                    operator=facts.authorization["operator"])
        self._fault(f"crash-before-{action}:{facts.feature.id}")
        return op

    def _end(self, facts: _Facts, op: str, status: str, *, detail: str = "", merge: str | None = None) -> None:
        with self.store.transaction():
            record = load_merge(self.store, facts.feature.id)
            assert record is not None
            entry = next(r for r in record.requests if r["op"] == op)
            entry.update(status=status, detail=sanitize(detail, 300), merge=merge, ended_at=utc_now())
            record.updated_at = utc_now()
            self.store.save_record("merge", record)
            self.store.append_event("automatic-merge-answered", feature=facts.feature.id, op=op, action=entry["action"],
                                    status=status, merge=merge, detail=entry["detail"])

    def _ask(self, facts: _Facts, action: str, send: Callable[[], Any], report: MergeReport) -> Any:
        """Record the request, send it, record the answer. None: not confirmed (the next step reads the PR first)."""
        op = self._begin(facts, action)
        try:
            answer = send()
        except CoordinatorError as exc:
            uncertain = isinstance(exc, GitHubUncertainWriteError)
            self._end(facts, op, "uncertain" if uncertain else "refused", detail=str(exc))
            report.deferred.append(f"{facts.feature.id}: the `{action}` request for PR #{facts.pr.number} "
                                   f"{'may have been applied' if uncertain else 'was refused'}: {sanitize(exc, 300)}")
            return None
        self._fault(f"crash-after-{action}:{facts.feature.id}")
        self._end(facts, op, "done", merge=getattr(answer, "sha", None))
        return answer

    def _ready(self, facts: _Facts, report: MergeReport) -> bool:
        number, node = int(facts.pr.number or 0), str(facts.review["binding"]["pr_node_id"])

        def send() -> bool:
            self.client.mark_feature_pull_request_ready(number, node)
            return True
        if not self._ask(facts, "ready", send, report):
            return False
        report.events.append(f"{facts.feature.id}: marked PR #{number} ready for its automatic merge")
        return True

    def _merge(self, facts: _Facts, report: MergeReport) -> None:
        number, head = int(facts.pr.number or 0), facts.pr.head_sha

        def send() -> Any:
            self.client.authorize_feature_merge(number, head)
            return self.client.merge_feature_pull_request(
                number, head, permitted=permitted)

        def permitted() -> str:
            signed = facts.authorization["sha256"]
            problem = ": ".join(filter(None, self._decide(facts, LAST)))
            return problem or ("" if facts.authorization["sha256"] == signed else "the authorization was replaced")
        answer = self._ask(facts, "merge", send, report)
        if answer is not None:
            report.events.append(f"{facts.feature.id}: merged PR #{number} at {head[:12]} into {AUTOMATIC_MERGE_BASE} "
                                 f"as {answer.sha[:12]} (authorized by {facts.authorization['operator']}, review "
                                 f"{facts.review['key']}); the next publication pass verifies and completes it")

    # -- status -------------------------------------------------------------------------------------------------------

    def status(self, feature_id: str) -> dict[str, Any]:
        """Every condition of one feature, read now (it changes nothing), and what an operator can sign."""
        try:
            facts = self._facts(feature_id)
        except KeyError as exc:
            raise CoordinatorError(f"no such feature: {feature_id}") from exc
        rows = []
        for name in CONDITIONS:
            try:
                problem = sanitize(getattr(self, f"_{name}")(facts), 600)
            except CoordinatorError as exc:
                problem = sanitize(f"not established: {exc}", 600)
            rows.append({"condition": name, "holds": not problem, "why": problem})
        record = load_merge(self.store, feature_id)
        return {"feature": feature_id, "issue": facts.record.issue_number, "enabled": self.cfg.enabled,
                "pr": facts.cand.number if facts.cand else None, "head": facts.cand.head_sha if facts.cand else None,
                "conditions": rows, "would_merge": self.cfg.enabled and all(row["holds"] for row in rows),
                "authorization": {"path": str(authorization_path(self.config, facts.record)),
                                  "namespace": AUTHORIZATION_NAMESPACE,
                                  "record": authorization_draft(self.config, facts.record, self.clock())},
                "requests": record.requests if record else [], "mismatch": record.mismatch if record else None}
