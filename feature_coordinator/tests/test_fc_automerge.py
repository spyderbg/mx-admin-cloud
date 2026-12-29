"""W4.6.3 (Issue #53): the automatic merge of an approved Issue's Draft PR into `dev` (automerge.py).

On the W4.3.3 publication rig (a bare `origin` with real pushes, fetches and merges, the persisted mock tracker,
recorded gates, fake reviewers) and real `ssh-keygen` signatures. GitHub's merge side is a transport under the REAL
GitHubClient, so its guards, routes and bodies are exercised: it reads the mock pull requests and merges in the bare
repository like GitHub (a merge commit of the branch's tip, refused for another SHA or a draft). No model, no real
GitHub, no network."""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access,too-many-arguments

from __future__ import annotations

import dataclasses
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml

from feature_coordinator import automerge, github_api
from feature_coordinator.automerge import (
    AUTHORIZATION_NAMESPACE, CONDITIONS, MAX_REQUESTS, MergeStep, authorization_draft, authorization_path,
)
from feature_coordinator.automerge_record import MergeRecord, load_merge
from feature_coordinator.autonomy import write_control
from feature_coordinator.cli import EXAMPLE_CONFIG
from feature_coordinator.cli import main as cli_main
from feature_coordinator.config import GitHubMergeConfig, config_from_mapping, default_config
from feature_coordinator.errors import ConfigError, PullRequestPolicyError, StateDirError
from feature_coordinator.github_api import MARK_READY, ApiResponse, GitHubClient, TransportFailure
from feature_coordinator.intake import load_intake
from feature_coordinator.issue_sync import SimulatedCrash
from feature_coordinator.issues import MockIssueTracker
from feature_coordinator.model import FeatureState, TaskState
from feature_coordinator.repair_record import RepairRecord
from feature_coordinator.review import load_review

from fc_helpers import git
from fc_integration_rig import OperatorKey
from test_fc_github_client import Scripted, client_for
from test_fc_intake import BODY, EDIT, OPERATOR, outside
from test_fc_publish import REPOSITORY, PubRig, github_origin, remote, remote_sha  # pylint: disable=unused-import
from test_fc_review import CHANGED, FakeReviewer, current, finding, ok, review, review_config

GUARDIAN = "GitGuardian Security Checks"


class GitHubSide:
    """What GitHub does with the merge step's requests, over the rig's mock PRs and bare repository."""

    def __init__(self) -> None:
        self.rig: PubRig | None = None
        self.sent: list[tuple[str, str, Any]] = []       # every write that reached GitHub
        self.checks: list[tuple[str, str, str | None]] = [(GUARDIAN, "completed", "success")]
        self.reviewers: list[str] = []
        self.mergeable: bool | None = True
        self.state = "clean"
        self.on_merge: Callable[[], None] | None = None  # right before GitHub merges
        self.fail: list[Exception | int] = []            # the next merge requests fail WITHOUT merging
        self.lost = False                                # the next merge is applied, its answer lost

    def _pull(self, number: int) -> dict[str, Any]:
        assert self.rig is not None
        pr = self.rig.tracker.get_pull_request(number)
        def end(ref: str, sha: str, repo: str) -> dict[str, Any]:
            return {"ref": ref, "sha": sha, "repo": {"full_name": repo}}
        return {"number": number, "id": pr.id, "node_id": pr.node_id, "title": pr.title, "body": pr.body,
                "state": pr.state, "draft": pr.draft, "merged": pr.merged, "merged_at": pr.merged_at or None,
                "merge_commit_sha": pr.merge_commit_sha or None, "user": {"login": pr.author},
                "head": end(pr.head, pr.head_sha, pr.head_repo),
                "base": end(pr.base, pr.base_sha or "0" * 40, pr.base_repo),
                "mergeable": self.mergeable, "mergeable_state": "draft" if pr.draft else self.state}

    def request(self, method: str, path: str, body: Any = None) -> ApiResponse:  # pylint: disable=too-many-return-statements
        assert self.rig is not None
        route = path.split("?")[0].removeprefix(f"repos/{REPOSITORY}/")
        number = int(match.group(1)) if (match := re.match(r"pulls/(\d+)", route)) else 0
        if method == "GET":
            if route.endswith("/check-runs"):
                sha = route.split("/")[1]
                runs = [{"id": n, "name": name, "status": status, "conclusion": done, "head_sha": sha}
                        for n, (name, status, done) in enumerate(self.checks, 1)]
                return ApiResponse(200, {}, {"total_count": len(runs), "check_runs": runs})
            if route.endswith("/statuses"):
                return ApiResponse(200, {}, [])
            if route.endswith("/reviews"):
                return ApiResponse(200, {}, [{"user": {"login": who}} for who in self.reviewers])
            return ApiResponse(200, {}, self._pull(number))
        self.sent.append((method, route, body))
        if route == "graphql":
            assert body["query"] == MARK_READY
            pr = next(p for p in self.rig.prs() if p.node_id == body["variables"]["id"])
            self.rig.tracker.update_pull_request(pr.number, draft=False)
            return ApiResponse(200, {}, {"data": {"markPullRequestReadyForReview": {"pullRequest": {
                "number": pr.number, "isDraft": False}}}})
        assert (method, route) == ("PUT", f"pulls/{number}/merge"), (method, route)
        if self.fail:
            failure = self.fail.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return ApiResponse(failure, {}, {"message": "not now"})
        pr = self.rig.tracker.get_pull_request(number)
        tip = remote_sha(self.rig.bare, pr.head)
        if pr.state != "open" or pr.draft or body != {"merge_method": "merge", "sha": tip}:
            return ApiResponse(405, {}, {"message": "Pull Request is not mergeable"})
        if self.on_merge:
            self.on_merge()
        merged = self.rig.merge_on_github(number)
        if self.lost:
            self.lost = False
            raise TransportFailure("timeout", maybe_applied=True)
        return ApiResponse(200, {}, {"merged": True, "sha": merged, "message": "Pull Request successfully merged"})

    def merges(self) -> list[Any]:
        return [body for method, _route, body in self.sent if method == "PUT"]


@pytest.fixture
def operator(tmp_path: Path) -> OperatorKey:
    key = OperatorKey(tmp_path / "operator")
    key.key = key.new_key(OPERATOR, namespaces=AUTHORIZATION_NAMESPACE)
    return key


def merge_config(operator: OperatorKey, tmp_path: Path, **merging: Any):
    config, records = review_config(), tmp_path / "authorizations"
    records.mkdir(mode=0o700, exist_ok=True)
    return dataclasses.replace(config, github=dataclasses.replace(
        config.github, min_write_interval_seconds=0.0,
        integration=dataclasses.replace(config.github.integration, operators=(OPERATOR,),
                                        allowed_signers=str(operator.allowed)),
        merge=GitHubMergeConfig(**{"enabled": True, "authorizations": str(records), "required_checks": (GUARDIAN,),
                                   **merging})))


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> GitHubSide:
    """The merge side of GitHub behind the real client, reachable through the rig's mock tracker."""
    side = GitHubSide()

    def client(tracker: MockIssueTracker) -> GitHubClient:
        if not hasattr(tracker, "merge_client"):
            assert side.rig is not None
            tracker.merge_client = GitHubClient(side, side.rig.config.github, sleep=lambda _s: None)  # type: ignore
        return tracker.merge_client  # type: ignore
    monkeypatch.setattr(MockIssueTracker, "live", True)
    for name in ("_call", "mark_feature_pull_request_ready", "authorize_feature_merge", "merge_feature_pull_request",
                 "list_pull_request_reviews"):
        monkeypatch.setattr(MockIssueTracker, name, lambda self, *a, _n=name, **k: getattr(client(self), _n)(*a, **k),
                            raising=False)
    return side


@pytest.fixture
def rig(repo: Path, state_dir: Path, github_origin: Path, operator: OperatorKey, tmp_path: Path,
        hub: GitHubSide) -> PubRig:
    hub.rig = PubRig(repo, state_dir, github_origin, config=merge_config(operator, tmp_path))
    return hub.rig


def sign(rig: PubRig, signer: OperatorKey, number: int, *, key: Path | None = None,
         namespace: str = AUTHORIZATION_NAMESPACE, text: str | None = None, **change: Any) -> Path:
    record = load_intake(rig.store, f"issue-{number}")
    assert record is not None
    draft = authorization_draft(rig.config, record, datetime.now(timezone.utc) - timedelta(minutes=1))
    path = authorization_path(rig.config, record)
    path.write_text(text if text is not None else json.dumps({**draft, **change}), encoding="utf-8")
    signer.sign(path, key=key, namespace=namespace)
    return path


def opened(rig: PubRig, *edits: Any, body: str = BODY) -> tuple[int, str, int]:
    """An approved Issue's task verified, its Draft PR published."""
    number = rig.issue(body=body)
    task_id = rig.script(number)
    rig.runners["cli"].script[task_id] = list(edits or (EDIT,))  # type: ignore[index]
    rig.approve(number)
    rig.poll()
    assert rig.coord.run_task(task_id).state is TaskState.VERIFIED
    report = rig.publish()
    assert report.ok, report.lines()
    return number, f"issue-{number}", report.created[f"issue-{number}"]


def ready(rig: PubRig, operator: OperatorKey, *edits: Any, result: Any = None) -> tuple[int, str, int]:
    """... reviewed and authorized: every condition holds."""
    number, feature_id, pr = opened(rig, *edits)
    assert review(rig, feature_id, FakeReviewer(result or ok("pass"))).ok
    sign(rig, operator, number)
    return number, feature_id, pr


def step(rig: PubRig, coord: Any = None, faults: tuple[str, ...] = (), **kwargs: Any):
    return MergeStep(coord or rig.coord, faults=faults, **kwargs).poll()


def dev(rig: PubRig) -> str:
    return remote_sha(rig.bare, "dev") or ""


def push_dev(rig: PubRig, tmp_path: Path) -> str:
    """Somebody else's change reaches `dev`."""
    work = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(rig.bare), str(work))
    (work / "OTHER.md").write_text("other\n", encoding="utf-8")
    git(work, "add", "-A")
    git(work, "-c", "user.name=O", "-c", "user.email=o@example.invalid", "-c", "commit.gpgsign=false", "commit",
        "-qm", "x")
    git(work, "push", "-q", "origin", "HEAD:dev")
    return dev(rig)


# -- configuration ---------------------------------------------------------------------------------------------------

def test_the_automatic_merge_is_off_by_default_and_documented() -> None:
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    assert config_from_mapping(data).github.merge == default_config().github.merge == GitHubMergeConfig()
    assert GitHubMergeConfig().enabled is False
    del data["github"]["merge"]  # an existing configuration without the section loads unchanged
    assert config_from_mapping(data).github.merge.enabled is False


def enabled_mapping() -> dict[str, Any]:
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    for name in ("intake", "publish", "review"):
        data["github"][name]["enabled"] = True
    data["github"]["integration"] = {"operators": [OPERATOR], "allowed_signers": "/home/op/signers"}
    data["github"]["merge"].update(enabled=True, authorizations="/home/op/merge", required_checks=[GUARDIAN])
    return data


def test_an_enabled_merge_needs_the_review_the_signers_and_dev() -> None:
    assert config_from_mapping(enabled_mapping()).github.merge.required_checks == (GUARDIAN,)
    for change, message in ((lambda d: d["github"]["review"].update(enabled=False), "needs github.review.enabled"),
                            (lambda d: d["github"]["integration"].update(operators=[]), "integration.operators"),
                            (lambda d: d["github"]["integration"].update(allowed_signers=""), "allowed_signers"),
                            (lambda d: d["github"]["merge"].update(authorizations=""), "absolute directory"),
                            (lambda d: d["github"]["merge"].update(authorizations="merge"), "absolute directory"),
                            (lambda d: d["feature"].update(base_branch="main"), "needs base_branch 'dev'"),
                            (lambda d: d["github"]["merge"].update(base="main"), "unknown github.merge keys"),
                            (lambda d: d["github"]["merge"].update(enabled="yes"), "true or false"),
                            (lambda d: d["github"]["merge"].update(required_checks="x"), "list of check names"),
                            (lambda d: d["github"]["merge"].update(required_checks=["a", "a"]), "distinct"),
                            (lambda d: d["github"]["merge"].update(poll_interval_seconds=5), "10..3600")):
        data = enabled_mapping()
        change(data)
        with pytest.raises(ConfigError, match=message):
            config_from_mapping(data)


# -- the whole path --------------------------------------------------------------------------------------------------

def test_a_reviewed_and_authorized_pr_is_merged_once_and_completed(rig: PubRig, hub: GitHubSide,
                                                                    operator: OperatorKey) -> None:
    number, feature_id, _pr = opened(rig)
    sign(rig, operator, number)  # the authorization does not depend on the PR
    feature, head = rig.feature(feature_id), rig.candidate(feature_id).head_sha
    names = [g.gate for g in feature.integration_evidence.gates]  # type: ignore[union-attr]
    assert "contract-check" in names and "cli-lint" in names  # integration AND task gates at this head
    held = step(rig)
    assert "review: there is no current" in held.waiting[0] and not hub.sent and not held.lines()
    assert review(rig, feature_id, FakeReviewer(ok("pass_with_notes", finding("minor"), finding("info")))).ok
    done = step(rig)
    assert len(done.events) == 2 and not (done.waiting or done.attention or done.deferred), done
    assert hub.merges() == [{"merge_method": "merge", "sha": head}] and [m for m, _r, _b in hub.sent] == ["POST", "PUT"]
    merge = dev(rig)
    assert git(rig.bare, "rev-parse", f"{merge}^1", f"{merge}^2").split() == [feature.base_sha, head]
    assert "publication verifies it" in step(rig).waiting[0] and len(hub.sent) == 2  # nothing is asked for twice
    assert rig.feature(feature_id).state is FeatureState.REVIEW  # publication completes it, not this step
    report = rig.publish()
    assert report.ok and report.completed == {feature_id: merge} and rig.remote(number).state == "closed"
    request = load_merge(rig.store, feature_id).requests[-1]  # type: ignore[union-attr]
    evidence = rig.candidate(feature_id).merge["automatic"]  # type: ignore[index]
    assert (request["status"], request["merge"]) == ("done", merge) and evidence["mismatch"] is None
    assert evidence["authorization"]["operator"] == OPERATOR and evidence["op"] == request["op"]
    (comment,) = rig.comments(number, "**Completed.**")
    assert "automatically by the Worker, authorized by" in comment and evidence["authorization"]["sha256"] in comment
    assert step(rig) == automerge.MergeReport() and len(hub.sent) == 2


def test_switched_off_nothing_is_read_or_merged(rig: PubRig, hub: GitHubSide, operator: OperatorKey) -> None:
    _number, feature_id, _pr = ready(rig, operator)
    off = rig.make(config=dataclasses.replace(rig.config, github=dataclasses.replace(
        rig.config.github, merge=dataclasses.replace(rig.config.github.merge, enabled=False))))
    calls = len(off.tracker.calls)
    assert step(rig, off) == automerge.MergeReport() and len(off.tracker.calls) == calls and not hub.sent
    status = MergeStep(off).status(feature_id)
    assert not status["would_merge"] and all(row["holds"] for row in status["conditions"]), status["conditions"]
    assert load_merge(rig.store, feature_id) is None


def test_a_persons_merge_is_completed_as_before(rig: PubRig, hub: GitHubSide, tmp_path: Path) -> None:
    _number, feature_id, pr = opened(rig)
    push_dev(rig, tmp_path)  # a person may merge into a `dev` that moved
    merge = rig.merge_on_github(pr)
    report = rig.publish()
    assert report.ok and report.completed == {feature_id: merge} and not hub.sent
    assert "automatic" not in rig.candidate(feature_id).merge  # type: ignore[operator]


# -- every condition refuses alone -----------------------------------------------------------------------------------

def _edited(rig: PubRig, mutate: Callable[[Any], None], feature_id: str) -> None:
    with rig.store.transaction():
        feature = rig.store.load_feature(feature_id)
        mutate(feature)
        rig.store.save_feature(feature)


def _drop_gate(rig: PubRig, feature_id: str) -> None:
    def mutate(feature: Any) -> None:
        kept = tuple(g for g in feature.integration_evidence.gates if g.gate != "cli-lint")
        feature.integration_evidence = dataclasses.replace(feature.integration_evidence, gates=kept)
    _edited(rig, mutate, feature_id)


def _fail_gate(rig: PubRig, feature_id: str) -> None:
    def mutate(feature: Any) -> None:
        gates = [dataclasses.replace(g, status="failed", exit_code=1) if g.gate == "cli-lint" else g
                 for g in feature.integration_evidence.gates]
        feature.integration_evidence = dataclasses.replace(feature.integration_evidence, gates=tuple(gates))
    _edited(rig, mutate, feature_id)


def _old_gates(rig: PubRig, feature_id: str) -> None:
    _edited(rig, lambda f: setattr(f, "integration_evidence", dataclasses.replace(
        f.integration_evidence, head_sha="a" * 40)), feature_id)


def _attempt(rig: PubRig, feature_id: str, status: str) -> None:
    cand = rig.candidate(feature_id)
    attempt = {"id": "a1", "number": 1, "status": status, "review": "r", "pr": cand.number,
               "review_head": cand.head_sha, "task": f"{feature_id}.cli", "findings": [], "revision": {"feedback": []}}
    with rig.store.transaction():
        rig.store.save_record("repair", RepairRecord(feature_id, 1, [attempt]))


CASES: dict[str, tuple[str, str, Callable[..., Any]]] = {
    "paused": ("worker", "paused", lambda rig, *_: write_control(rig.store, pause=True)),
    "claim": ("state", "claims or launches", lambda rig, _hub, fid, _pr: _claimed(rig, fid)),
    "open-revision": ("state", "revision 1 is in progress", lambda rig, _hub, fid, _pr: _attempt(rig, fid, "started")),
    "failed-revision": ("state", "a requested change was not made",
                        lambda rig, _hub, fid, _pr: _attempt(rig, fid, "failed")),
    "publication-stopped": ("state", "publication is stopped", lambda rig, _hub, fid, _pr: _edited(
        rig, lambda f: setattr(f.pull_request, "attention", {"reason": "x"}), fid)),
    "gate-missing": ("gates", "missing gates ['cli-lint']", lambda rig, _hub, fid, _pr: _drop_gate(rig, fid)),
    "gate-failed": ("gates", "failing gates ['cli-lint']", lambda rig, _hub, fid, _pr: _fail_gate(rig, fid)),
    "gate-stale": ("gates", "evidence is bound to aaaaaaaaaaaa", lambda rig, _hub, fid, _pr: _old_gates(rig, fid)),
    "comment": ("comments", "someone commented", lambda rig, _hub, _fid, pr: rig.tracker.add_comment_as(
        pr, "wait, please", OPERATOR)),
    "forged-marker": ("comments", "someone commented", lambda rig, _hub, _fid, pr: rig.tracker.add_comment_as(
        pr, "<!-- feature-coordinator:op v1 coordinator=mx-admin-cloud.feature-coordinator key=a op=b --> no",
        OPERATOR)),
    "github-review": ("comments", "someone commented", lambda _rig, hub, *_: hub.reviewers.append(OPERATOR)),
    "head-moved": ("candidate", "no longer the verified candidate", lambda rig, _hub, _fid, pr:
                   rig.tracker.update_pull_request(pr, head_sha="b" * 40)),
    "retargeted": ("candidate", "it targets 'main'", lambda rig, _hub, _fid, pr: rig.tracker.update_pull_request(
        pr, base="main")),
    "issue-changed": ("candidate", "approval no longer holds", lambda rig, _hub, fid, _pr: outside(
        rig, int(fid.split("-")[1]), body="Something else")),
    "conflict": ("github", "not mergeable", lambda _rig, hub, *_: setattr(hub, "mergeable", False)),
    "check-failed": ("github", "Tests: fail", lambda _rig, hub, *_: hub.checks.append(
        ("Tests", "completed", "failure"))),
    "check-running": ("github", "Tests: pending", lambda _rig, hub, *_: hub.checks.append(
        ("Tests", "in_progress", None))),
    "check-missing": ("github", f"{GUARDIAN}: pending", lambda _rig, hub, *_: hub.checks.clear()),
    "check-skipped": ("github", "skipped is not a success", lambda _rig, hub, *_: hub.checks.__setitem__(
        0, (GUARDIAN, "completed", "skipped"))),
}


def _claimed(rig: PubRig, feature_id: str) -> None:
    with rig.store.transaction():
        rig.store.save_claim(f"{feature_id}.cli", {"task_id": f"{feature_id}.cli", "role": "cli"})


@pytest.mark.parametrize("case", CASES)
def test_each_condition_refuses_alone(rig: PubRig, hub: GitHubSide, operator: OperatorKey, case: str) -> None:
    condition, reason, break_it = CASES[case]
    _number, feature_id, pr = ready(rig, operator)
    assert all(row["holds"] for row in MergeStep(rig.coord).status(feature_id)["conditions"])  # the control
    break_it(rig, hub, feature_id, pr)
    report = step(rig)
    assert len(report.waiting) == 1 and f"not merged automatically: {condition}: " in report.waiting[0], report
    assert reason in report.waiting[0] and not hub.sent and load_merge(rig.store, feature_id) is None
    status = MergeStep(rig.coord).status(feature_id)
    assert not status["would_merge"] and condition in [r["condition"] for r in status["conditions"] if not r["holds"]]


def test_a_dev_that_moved_is_never_merged_into(rig: PubRig, hub: GitHubSide, operator: OperatorKey,
                                               tmp_path: Path) -> None:
    ready(rig, operator)
    push_dev(rig, tmp_path)
    assert "base: dev is at" in step(rig).waiting[0] and not hub.sent


@pytest.mark.parametrize("result, reason", [
    (ok("request_changes", finding("major")), "the AI review's outcome is REQUEST_CHANGES"),
    (ok("request_changes"), "there is no current, published AI review")], ids=["request-changes", "error"])
def test_only_a_passing_review_counts(rig: PubRig, hub: GitHubSide, operator: OperatorKey, result: Any,
                                      reason: str) -> None:
    number, feature_id, _pr = opened(rig)
    review(rig, feature_id, FakeReviewer(result))
    sign(rig, operator, number)
    assert f"review: {reason}" in step(rig).waiting[0] and not hub.sent


def _stored(rig: PubRig, feature_id: str, **change: Any) -> None:
    """The current review entry with *change* (None: the key is missing), as an earlier version may have left it."""
    with rig.store.transaction():
        record = load_review(rig.store, feature_id)
        assert record is not None and record.current is not None
        entry = record.entry(record.current)
        assert entry is not None
        for key, value in change.items():
            entry[key] = value
            if value is None:
                del entry[key]
        rig.store.save_record("review", record)


@pytest.mark.parametrize("text", ["The migration order could not be judged.", "Only the supplied diff was reviewed.",
                                  "none"])
def test_any_limitation_the_reviewer_reports_blocks(rig: PubRig, hub: GitHubSide, operator: OperatorKey,
                                                    text: str) -> None:
    """Whatever it says: the prompt tells the reviewer what is no limitation, no text is judged afterwards."""
    number, feature_id, _pr = opened(rig)
    assert review(rig, feature_id, FakeReviewer(ok("pass", limitations=(text,)))).outcome == "PASS_WITH_NOTES"
    sign(rig, operator, number)
    waiting = step(rig).waiting[0]
    assert "review: the AI review is incomplete: it reports 1 limitation(s)" in waiting and text not in waiting
    assert not hub.sent
    _stored(rig, feature_id, limitations=None)  # not recorded is not the same as none
    assert "review: the AI review is incomplete" in step(rig).waiting[0] and not hub.sent
    _stored(rig, feature_id, limitations=[])  # the control: nothing else held it
    assert len(step(rig).events) == 2 and len(hub.merges()) == 1


@pytest.mark.parametrize("ran", ["opus", "claude-opus-5-6", "opusplan", "CLI default"])
def test_a_reviewer_of_the_implementers_model_family_does_not_count(rig: PubRig, hub: GitHubSide, operator: OperatorKey,
                                                                    ran: str) -> None:
    _number, feature_id, _pr = ready(rig, operator)
    agent = rig.config.providers["claude"].name
    with rig.store.transaction():  # the Worker's own record of the launch; the configuration may have changed since
        rig.store.append_event("worker-agent-started", task=f"{feature_id}.cli", agent=agent, model="sonnet")
    assert MergeStep(rig.coord)._decide(MergeStep(rig.coord)._facts(feature_id)) == ("", "")
    with rig.store.transaction():
        rig.store.append_event("worker-agent-started", task=f"{feature_id}.cli", agent=agent, model=ran)
    assert "is not known to differ from the implementer's" in step(rig).waiting[0] and not hub.sent


def test_content_the_reviewer_did_not_see_is_never_merged(rig: PubRig, hub: GitHubSide, operator: OperatorKey) -> None:
    binary = dataclasses.replace(EDIT, path="cli/src/data.bin", content="a\0b")
    _number, feature_id, _pr = ready(rig, operator, EDIT, binary)
    assert "content: the reviewer did not see everything" in step(rig).waiting[0] and not hub.sent
    assert "cli/src/data.bin" in MergeStep(rig.coord)._content(MergeStep(rig.coord)._facts(feature_id))


def test_content_the_coordinator_redacted_is_never_merged(rig: PubRig, hub: GitHubSide, operator: OperatorKey) -> None:
    token = "ghp_" + "a" * 36  # a text the reviewer got without it: every file's diff was shown, but not everything
    number, feature_id, _pr = opened(rig, body=f"{BODY}\nUse {token} for the export.")
    assert review(rig, feature_id, FakeReviewer(ok("pass"))).outcome == "PASS_WITH_NOTES"
    sign(rig, operator, number)
    waiting = step(rig).waiting[0]
    assert "content: the reviewer did not see everything: 1 credential-like string" in waiting and not hub.sent
    assert token not in waiting


def test_a_diff_hidden_by_gitattributes_is_never_merged(rig: PubRig, hub: GitHubSide, operator: OperatorKey) -> None:
    hidden = dataclasses.replace(EDIT, path="cli/src/.gitattributes", content="*.py -diff\n")
    ready(rig, operator, EDIT, hidden)
    waiting = step(rig).waiting[0]
    assert f"no content of these files was shown: ['{CHANGED}']" in waiting and not hub.sent


def test_a_diff_that_shows_something_else_than_the_reviewed_one_is_never_merged(
        rig: PubRig, hub: GitHubSide, operator: OperatorKey) -> None:
    """The PR head does not move, but what Git shows of it does: here a setting of the checkout."""
    _number, feature_id, pr = ready(rig, operator)
    entry, head = current(rig, feature_id), rig.candidate(feature_id).head_sha
    git(rig.repo, "config", "diff.noprefix", "true")
    waiting = step(rig).waiting[0]
    given = f"the diff it was given (sha256 {entry['diff_sha256'][:12]}) is not the one this head shows now"
    assert f"content: the reviewer did not see everything: {given}" in waiting and not hub.sent, waiting
    assert (rig.tracker.get_pull_request(pr).head_sha, entry["binding"]["head_sha"]) == (head, head)
    git(rig.repo, "config", "--unset", "diff.noprefix")
    _stored(rig, feature_id, diff_sha256="")
    assert "(sha256 not recorded) is not the one" in step(rig).waiting[0] and not hub.sent
    _stored(rig, feature_id, diff_sha256=None)
    assert "(sha256 not recorded) is not the one" in step(rig).waiting[0] and not hub.sent
    _stored(rig, feature_id, diff_sha256=entry["diff_sha256"])  # the control: the same diff as reviewed
    assert len(step(rig).events) == 2 and len(hub.merges()) == 1


def test_a_diff_hidden_at_the_review_and_shown_now_is_never_merged(rig: PubRig, hub: GitHubSide,
                                                                   operator: OperatorKey) -> None:
    number, feature_id, _pr = opened(rig)
    attributes = rig.repo / ".git" / "info" / "attributes"
    attributes.parent.mkdir(exist_ok=True)
    attributes.write_text("*.py -diff\n", encoding="utf-8")
    assert review(rig, feature_id, FakeReviewer(ok("pass"))).outcome == "PASS_WITH_NOTES"
    sign(rig, operator, number)
    attributes.unlink()  # built again now, the input shows the whole change
    assert "because a Git attribute hides it" in step(rig).waiting[0] and not hub.sent
    _stored(rig, feature_id, coordinator_notes=[])  # a review recorded before hidden files were reported
    waiting = step(rig).waiting[0]
    assert "is not the one this head shows now" in waiting and "hides" not in waiting and not hub.sent


def test_an_approval_required_path_needs_a_person(rig: PubRig, hub: GitHubSide, operator: OperatorKey) -> None:
    ready(rig, operator)
    cli = rig.config.roles["cli"]
    strict = rig.make(config=dataclasses.replace(  # the file needs an approval grant now
        rig.config, approval_required=(*rig.config.approval_required, CHANGED),
        roles={**rig.config.roles, "cli": dataclasses.replace(cli, excluded=(*cli.excluded, CHANGED))}))
    assert f"paths: changed path(s) that need a person's approval: ['{CHANGED}']" in step(rig, strict).waiting[0]
    assert not hub.sent


# -- the operator's authorization ------------------------------------------------------------------------------------

def _late(**delta: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("change, reason", [
    ({"issue": 99}, "its issue is 99"), ({"spec_sha256": "0" * 64}, "its spec_sha256 is"),
    ({"approval_sha256": "0" * 64}, "its approval_sha256 is"), ({"repository": "spyderbg/other"}, "its repository is"),
    ({"base": "main"}, "its base is 'main'"), ({"kind": "w47-integration-approval"}, "its kind is"),
    ({"operator": "someone"}, "is not in github.integration.operators"), ({"version": True}, "wrong type"),
    ({"issued_at": _late(hours=-2), "expires_at": _late(hours=-1)}, "it expired at"),
    ({"issued_at": _late(hours=1), "expires_at": _late(hours=2)}, "issued in the future"),
    ({"expires_at": _late(days=8)}, "lifetime exceeds 7 days"), ({"note": "x"}, "exactly the fields"),
    ({"expires_at": _late(days=-1)}, "later than issued_at"),
])
def test_an_authorization_that_does_not_fit_authorizes_nothing(rig: PubRig, hub: GitHubSide, operator: OperatorKey,
                                                               change: dict[str, Any], reason: str) -> None:
    number, _feature_id, _pr = ready(rig, operator)
    sign(rig, operator, number, **change)
    waiting = step(rig).waiting[0]
    assert "authorization: " in waiting and reason in waiting and not hub.sent


def test_a_signature_that_does_not_verify_authorizes_nothing(rig: PubRig, hub: GitHubSide,
                                                             operator: OperatorKey) -> None:
    number, feature_id, _pr = ready(rig, operator)
    path = sign(rig, operator, number)

    def refused(reason: str) -> None:
        waiting = step(rig).waiting[0]
        assert "authorization: " in waiting and reason in waiting and not hub.sent, waiting
    good = path.read_text(encoding="utf-8")
    path.write_text(good + " ", encoding="utf-8")                                     # changed after it was signed
    refused("does not verify")
    sign(rig, operator, number, namespace="mx-admin-cloud-integration-approval@feature-coordinator")
    refused("does not verify")                                                        # an approval of another kind
    sign(rig, operator, number, key=operator.new_key("intruder", allow=False))
    refused("does not verify")                                                        # not an operator's key
    sign(rig, operator, number, text=good.replace('"issue":', '"issue": 1, "issue":'))
    refused("a key occurs twice")
    Path(f"{path}.sig").unlink()
    refused("cannot read")
    path.unlink()
    refused("no signed merge authorization")                                          # revoked: the file is gone
    sign(rig, operator, number)
    assert all(r["holds"] for r in MergeStep(rig.coord).status(feature_id)["conditions"])
    operator.revoke_all()                                                             # revoked: the key is gone
    refused("does not verify")


def test_the_authorizations_stay_outside_the_checkout(rig: PubRig, operator: OperatorKey, tmp_path: Path) -> None:
    _number, feature_id, _pr = ready(rig, operator)
    inside = rig.make(config=merge_config(operator, tmp_path, authorizations=str(rig.repo / "auth")))
    assert "inside the repository checkout" in MergeStep(inside)._authorization(MergeStep(inside)._facts(feature_id))


# -- the last moment -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("change", ["revoked", "replaced", "dev", "head", "retargeted", "draft", "paused",
                                    "issue-edited", "issue-closed", "comment", "github-review", "check-failed",
                                    "check-rerun", "check-gone", "check-unreadable"])
def test_a_change_after_the_checks_and_before_the_request_sends_no_merge(  # pylint: disable=too-many-locals
        rig: PubRig, hub: GitHubSide, operator: OperatorKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        change: str) -> None:
    number, feature_id, pr = ready(rig, operator)
    path, before = Path(rig.config.github.merge.authorizations) / f"issue-{number}.json", dev(rig)
    changes: dict[str, tuple[Callable[[], Any], str]] = {
        "revoked": (path.unlink, "no signed merge authorization"),
        "replaced": (lambda: sign(rig, operator, number, expires_at=_late(days=3)), "the authorization was replaced"),
        "dev": (lambda: push_dev(rig, tmp_path), "base: dev is at"),
        "head": (lambda: rig.tracker.update_pull_request(pr, head_sha="c" * 40), "its head is cccccccccccc"),
        "retargeted": (lambda: rig.tracker.update_pull_request(pr, base="main"), "it targets 'main'"),
        "draft": (lambda: rig.tracker.update_pull_request(pr, draft=True), "it is a draft"),
        "paused": (lambda: write_control(rig.store, pause=True), "worker: the Worker is paused"),
        "issue-edited": (lambda: outside(rig, number, body="Something else"),
                         "approval: the Issue's approval no longer holds: the Issue's title or body changed"),
        "issue-closed": (lambda: outside(rig, number, state="closed"), "was closed on GitHub"),
        "comment": (lambda: rig.tracker.add_comment_as(pr, "wait, please", OPERATOR), "comments: someone commented"),
        "github-review": (lambda: hub.reviewers.append(OPERATOR), "comments: someone commented"),
        "check-failed": (lambda: hub.checks.append((GUARDIAN, "completed", "failure")), f"github: checks on the PR "
                         f"head: {GUARDIAN}: fail"),
        "check-rerun": (lambda: hub.checks.append((GUARDIAN, "in_progress", None)), f"{GUARDIAN}: pending"),
        "check-gone": (hub.checks.clear, f"{GUARDIAN}: pending"),
        "check-unreadable": (lambda: hub.checks.append((GUARDIAN, "?", None)), "run 2 lacks its status")}
    act, reason = changes[change]
    original = GitHubClient.authorize_feature_merge

    def late(self: GitHubClient, *args: Any) -> None:  # every condition was just found to hold
        original(self, *args)
        act()
    monkeypatch.setattr(GitHubClient, "authorize_feature_merge", late)
    report = step(rig)
    assert reason in report.deferred[0] and "was refused" in report.deferred[0], report
    assert not hub.merges() and rig.feature(feature_id).state is FeatureState.REVIEW
    assert change == "dev" or dev(rig) == before
    assert load_merge(rig.store, feature_id).requests[-1]["status"] == "refused"  # type: ignore[union-attr]


def test_the_pr_itself_is_read_last(rig: PubRig, hub: GitHubSide, operator: OperatorKey,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """The other last checks take a few requests: a PR retargeted while they run is not merged into its new base."""
    _number, feature_id, pr = ready(rig, operator)
    original = MergeStep._worker

    def late(self: MergeStep, facts: Any) -> str:
        record = load_merge(rig.store, feature_id)
        if record and record.requests[-1]["action"] == "merge":  # the last check of the last round
            rig.tracker.update_pull_request(pr, base="main")
        return original(self, facts)
    monkeypatch.setattr(MergeStep, "_worker", late)
    assert automerge.LAST[-1] == "worker" and "it targets 'main'" in step(rig).deferred[0] and not hub.merges()


def test_a_dev_that_moves_while_github_merges_is_detected_afterwards(
        rig: PubRig, hub: GitHubSide, operator: OperatorKey, tmp_path: Path) -> None:
    """The race GitHub's API cannot exclude: its merge request names the head, not the base."""
    _number, feature_id, pr = ready(rig, operator)
    hub.on_merge = lambda: push_dev(rig, tmp_path)
    assert len(step(rig).events) == 2
    with pytest.raises(SimulatedCrash):  # the finding and the stop are one write: a crash never turns into acceptance
        rig.publish(faults=(f"crash-after-mismatch:{feature_id}",))
    stopped = rig.publish()
    assert "the base branch had moved" in stopped.attention[0] and rig.feature(feature_id).state is FeatureState.REVIEW
    assert "the base branch had moved" in rig.publish().attention[0]  # it stays stopped
    _edited(rig, lambda f: setattr(f.pull_request, "attention", None), feature_id)  # the operator's `publish reset`
    assert rig.publish().completed == {feature_id: dev(rig)}
    assert "had moved" in rig.candidate(feature_id).merge["automatic"]["mismatch"]  # type: ignore[index]
    assert len(hub.merges()) == 1 and pr == rig.candidate(feature_id).number


# -- interruptions ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("fault", ["crash-before-ready", "crash-after-ready", "crash-before-merge",
                                   "crash-after-merge"])
def test_a_crash_at_any_point_merges_exactly_once(rig: PubRig, hub: GitHubSide, operator: OperatorKey,
                                                  fault: str) -> None:
    _number, feature_id, _pr = ready(rig, operator)
    with pytest.raises(SimulatedCrash):
        step(rig, faults=(f"{fault}:{feature_id}",))
    for _cycle in range(2):  # a restarted Worker: publication first, then this step
        rig.coord = rig.make()
        assert rig.publish().ok
        assert not step(rig).attention
    assert rig.publish().ok and rig.feature(feature_id).state is FeatureState.DONE and len(hub.merges()) == 1
    assert rig.feature(feature_id).merged_sha == dev(rig)


def test_a_lost_answer_is_found_merged_and_never_repeated(rig: PubRig, hub: GitHubSide, operator: OperatorKey) -> None:
    _number, feature_id, _pr = ready(rig, operator)
    hub.lost = True
    assert "may have been applied" in step(rig).deferred[0]
    assert "is merged" in step(rig).waiting[0] and len(hub.merges()) == 1  # read first: nothing is sent again
    assert rig.publish().completed == {feature_id: dev(rig)}
    assert rig.candidate(feature_id).merge["automatic"]["mismatch"] is None  # type: ignore[index]


def test_failed_requests_are_repeated_only_while_everything_holds_and_bounded(rig: PubRig, hub: GitHubSide,
                                                                              operator: OperatorKey) -> None:
    _number, feature_id, _pr = ready(rig, operator)
    hub.fail = [502, 405, TransportFailure("timeout", maybe_applied=True), 502]
    for _attempt in range(MAX_REQUESTS):
        assert step(rig).deferred
    stopped = step(rig)
    assert "3 `merge` requests" in stopped.attention[0] and (stopped.service_state() or ("",))[0] == "NEEDS_ATTENTION"
    assert len(hub.merges()) == MAX_REQUESTS and rig.feature(feature_id).state is FeatureState.REVIEW
    record = load_merge(rig.store, feature_id)
    statuses = [r["status"] for r in (record.requests if record else []) if r["action"] == "merge"]
    assert statuses == ["uncertain", "refused", "uncertain"]


def test_a_pr_turned_back_into_a_draft_is_left_to_the_person(rig: PubRig, hub: GitHubSide,
                                                             operator: OperatorKey) -> None:
    _number, _feature_id, pr = ready(rig, operator)
    hub.state = "unknown"  # GitHub has not computed the mergeability of the ready PR yet
    first = step(rig)
    assert len(first.events) == 1 and "has not computed" in first.waiting[0] and not hub.merges()
    hub.state = "clean"
    rig.tracker.update_pull_request(pr, draft=True)
    assert "turned it back into a draft" in step(rig).waiting[0] and len(hub.sent) == 1


def test_a_busy_lock_defers_the_step(rig: PubRig, hub: GitHubSide, operator: OperatorKey) -> None:
    ready(rig, operator)
    with rig.store.locks.review().acquire():
        assert "in progress" in step(rig).deferred[0] and not hub.sent
    assert len(step(rig).events) == 2  # and the locks it did take were released


def test_the_merge_record_is_strict() -> None:
    good = MergeRecord("issue-1", 1).to_dict()
    assert MergeRecord.from_dict(good) == MergeRecord("issue-1", 1, updated_at=good["updated_at"])
    for change in ({"schema_version": 2}, {"extra": 1}, {"requests": [{"action": "squash", "status": "sent"}]},
                   {"requests": [{"action": "merge", "status": "?"}]}):
        with pytest.raises(StateDirError):
            MergeRecord.from_dict({**good, **change})


# -- the Worker service: one feature after another -------------------------------------------------------------------

def test_the_service_merges_two_features_in_a_row_each_from_the_current_dev(
        rig: PubRig, hub: GitHubSide, operator: OperatorKey, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("feature_coordinator.review_worker.reviewer_available", lambda _config: "")
    stale, tips = git(rig.repo, "rev-parse", "dev").strip(), [dev(rig)]
    for path in ("cli/src/one.py", "cli/src/two.py"):
        number = rig.issue()
        feature_id = f"issue-{number}"
        rig.runners["cli"].script[f"{feature_id}.cli"] = [dataclasses.replace(EDIT, path=path)]  # type: ignore[index]
        rig.approve(number)

        def has_pr(_service: Any, fid: str = feature_id) -> bool:
            found = [f for f in rig.store.list_features() if f.id == fid]
            return bool(found and found[0].pull_request and found[0].pull_request.number)
        assert rig.service(until=has_pr).run() == 0 and has_pr(None), rig.out[-10:]
        assert rig.feature(feature_id).base_sha == tips[-1]
        assert review(rig, feature_id, FakeReviewer(ok("pass"))).ok
        sign(rig, operator, number)
        assert rig.service(until=lambda _s, fid=feature_id: rig.feature(fid).state is FeatureState.DONE).run() == 0
        assert rig.feature(feature_id).merged_sha == dev(rig), rig.out[-10:]
        tips.append(dev(rig))
    assert len(set(tips)) == 3 and len(hub.merges()) == 2
    assert git(rig.repo, "rev-parse", "dev").strip() == stale  # the checkout's own `dev` is nobody's business here


# -- the client's boundary, the command ------------------------------------------------------------------------------

def test_the_client_merges_only_what_was_authorized_once() -> None:
    settings = default_config().github
    client, _clock = client_for(Scripted(), settings)
    for call in (lambda: client.authorize_feature_merge(5, "a" * 40),
                 lambda: client.mark_feature_pull_request_ready(5, "x"),
                 lambda: client.merge_feature_pull_request(5, "a" * 40, permitted=lambda: "")):
        with pytest.raises(PullRequestPolicyError, match="merge.enabled is false"):
            call()
    client, _clock = client_for(Scripted(), dataclasses.replace(settings, merge=GitHubMergeConfig(
        enabled=True, authorizations="/x")))
    with pytest.raises(PullRequestPolicyError, match="not authorized"):
        client.merge_feature_pull_request(5, "a" * 40, permitted=lambda: "")
    client.authorize_feature_merge(5, "a" * 40)
    with pytest.raises(PullRequestPolicyError, match="not authorized"):
        client.merge_feature_pull_request(5, "b" * 40, permitted=lambda: "")
    with pytest.raises(PullRequestPolicyError, match="not authorized"):  # used up by the refused one
        client.merge_feature_pull_request(5, "a" * 40, permitted=lambda: "")
    with pytest.raises(PullRequestPolicyError, match="full head commit"):
        client.authorize_feature_merge(5, "abc")
    with pytest.raises(PullRequestPolicyError, match="GitHub Projects"):  # no other caller marks a PR ready
        client.graphql(MARK_READY, {"id": "x"}, mutation=True)
    with pytest.raises(PullRequestPolicyError, match="is merged only through"):  # nor by its raw route
        client._call("PUT", "repos/a/b/pulls/5/merge", idempotent=False)
    assert client.requests == 0 and github_api.MARK_READY.count("mutation") == 1


def test_the_status_command_lists_every_condition_and_the_record_to_sign(
        rig: PubRig, hub: GitHubSide, operator: OperatorKey, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    number, feature_id, _pr = opened(rig)
    monkeypatch.setattr("feature_coordinator.automerge_commands._coordinator", lambda _args, _config: rig.coord)
    assert cli_main(["github", "merge", "status", feature_id]) == 0
    out = capsys.readouterr().out
    assert "HOLD review" in out and "HOLD authorization" in out and AUTHORIZATION_NAMESPACE in out
    record = json.loads(out[out.index("{"):out.rindex("}") + 1])  # exactly what is printed can be signed and used
    sign(rig, operator, number, text=json.dumps(record, indent=2))
    review(rig, feature_id, FakeReviewer(ok("pass")))
    assert cli_main(["github", "merge", "status", feature_id, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["would_merge"] and [r["condition"] for r in data["conditions"]] == list(CONDITIONS) and not hub.sent
