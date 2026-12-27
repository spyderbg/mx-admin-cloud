"""W4.7 (Issue #65) with W4.6.2 (Issue #67): an integration job of the Worker's own Draft PR that needs a repair.

The integration job never patches or follows its source. The repair is an operator's revision of the same Draft PR
(revision.py, run by the real repair step on the rig of test_fc_revision.py), and the revised head is a NEW integration
job over the same checkout, state directory and mock GitHub: linked to the old one, with nothing carried over. No model,
no real GitHub, no network."""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access,unused-import

from __future__ import annotations

import dataclasses
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from feature_coordinator import integration_intake
from feature_coordinator.config import GitHubRevisionConfig
from feature_coordinator.integration import IntegrationJob, JobState, abort_job
from feature_coordinator.integration_recovery import diagnose, diagnosis_lines, repair_routing
from feature_coordinator.integration_schema import IntegrationError
from feature_coordinator.integration_worker import feature_work_pending
from feature_coordinator.model import TaskState

from fc_helpers import git
from fc_integration_rig import OperatorKey, REPOSITORY, Rig, integration_config, request_for
from test_fc_integration_validate import FakeGates
from test_fc_publish import PubRig, github_origin, remote, remote_sha
from test_fc_repair import agent, follows, last, step
from test_fc_revalidate import local_head
from test_fc_review import FakeReviewer, current, ok, review
from test_fc_revision import ask, noted, revise, rig

pytestmark = pytest.mark.usefixtures("follows")   # the PR's head follows its branch, as on GitHub


@pytest.fixture
def jobs(rig: PubRig, github_origin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Integration jobs over the Worker's own checkout, state directory and GitHub."""
    real = integration_intake.github_repository_of
    monkeypatch.setattr(integration_intake, "github_repository_of",
                        lambda url, host: REPOSITORY if url == str(github_origin) else real(url, host))
    key = OperatorKey(tmp_path / "operator")
    authors = set(git(rig.repo, "log", "--all", "--format=%ae").split())
    settings = integration_config(key.allowed, known_authors=tuple(sorted(authors))).github.integration
    config = dataclasses.replace(rig.config, github=dataclasses.replace(rig.config.github, integration=settings))
    return Rig(rig.repo, rig.state, key, config=config, client=rig.tracker)


def job_of(jobs: Rig, rig: PubRig, feature_id: str, pr: int, head: str, **intake: Any) -> IntegrationJob:
    """An approved, inspected job for the PR at *head* (its authors are known by now)."""
    authors = set(git(rig.repo, "log", "--all", "--format=%ae").split())
    integration = dataclasses.replace(jobs.config.github.integration, known_authors=tuple(sorted(authors)))
    jobs.config = dataclasses.replace(jobs.config, github=dataclasses.replace(jobs.config.github,
                                                                              integration=integration))
    wanted = request_for(rig.repo, head, source_ref=rig.feature(feature_id).branch, pr_number=pr,
                         issue=int(feature_id.removeprefix("issue-")))
    report = integration_intake.IntegrationIntake(jobs.store, jobs.config, jobs.git, pr_client=lambda: jobs.client
                                                  ).run(wanted, apply=True, **intake)
    assert report.outcome == "accepted", (report.reasons, report.deferred)
    job_id = report.job["job_id"]
    assert jobs.approve(job_id)["outcome"] == "recorded"
    inspected = jobs.inspect(job_id)
    assert inspected.outcome == "passed", (inspected.reasons, inspected.deferred)
    return jobs.jobs.load(job_id)


def test_the_workers_own_pr_is_repaired_by_a_revision_and_the_new_head_is_a_new_linked_job(rig: PubRig, jobs: Rig):
    _number, task_id, feature_id, pr, old_head = noted(rig)
    old = job_of(jobs, rig, feature_id, pr, old_head)
    preview = jobs.validate(old.job_id, apply=False)
    assert preview.gates, (preview.outcome, preview.reasons, preview.deferred)
    gate = preview.gates[0]["gate"]
    assert jobs.validate(old.job_id, gates=FakeGates({gate: "failed"})).outcome == "failed"
    old = jobs.jobs.load(old.job_id)
    assert old.state is JobState.NEEDS_REPAIR
    # the report names the existing revision command for exactly this PR
    routing = repair_routing(old, jobs.config, jobs.store)
    assert any(f"`github revision request {feature_id} --pr {pr} --review KEY" in text and "is false" not in text
               for text in routing["next"]), routing["next"]
    assert any(f"--pr {pr} --supersede {old.job_id}" in text for text in routing["next"])
    text = "\n".join(diagnosis_lines(diagnose(old, jobs.config, store=jobs.store)))
    assert f"github revision request {feature_id}" in text
    off = dataclasses.replace(jobs.config, github=dataclasses.replace(jobs.config.github,
                                                                      revision=GitHubRevisionConfig()))
    assert any("github.revision.enabled is false" in t for t in repair_routing(old, off, jobs.store)["next"])
    # W4.6.2 repairs the same PR: fast-forward, one PR, a new review of the new head
    new_head = revise(rig, feature_id, task_id, feedback=(f"The gate {gate} fails.",))
    assert new_head != old_head and remote_sha(rig.bare, rig.feature(feature_id).branch) == new_head
    subprocess.run(["git", "-C", str(rig.repo), "merge-base", "--is-ancestor", old_head, new_head], check=True)
    assert review(rig, feature_id, FakeReviewer(ok("pass"))).ok
    assert current(rig, feature_id)["binding"]["head_sha"] == new_head and len(rig.prs()) == 1
    # the old job did not follow it, and must be ended before the new head becomes a job that names it
    assert jobs.jobs.load(old.job_id).to_dict() == old.to_dict()
    with pytest.raises(IntegrationError, match="still open"):
        job_of(jobs, rig, feature_id, pr, new_head, supersede=old.job_id)
    abort_job(jobs.jobs, old.job_id, "repaired by a revision", actor="spyderbg", apply=True)
    new = job_of(jobs, rig, feature_id, pr, new_head, supersede=old.job_id)
    assert new.supersedes == old.job_id and new.source["sha"] == new_head
    assert [e["kind"] for e in new.evidence] == ["inspection"] and new.evidence[0]["pr_match"]["number"] == pr
    assert not {a["record_sha256"] for a in new.approvals} & {a["record_sha256"] for a in old.approvals}
    assert jobs.validate(new.job_id, gates=FakeGates()).outcome == "validated"
    assert len(rig.prs()) == 1


def test_a_revision_makes_a_running_integration_job_of_the_same_pr_stale(rig: PubRig, jobs: Rig):
    _number, task_id, feature_id, pr, old_head = noted(rig)
    job = job_of(jobs, rig, feature_id, pr, old_head)
    new_head = revise(rig, feature_id, task_id)
    gates = FakeGates()
    assert jobs.validate(job.job_id, gates=gates).outcome == "stale" and not gates.calls
    stale = jobs.jobs.load(job.job_id)
    assert stale.state is JobState.STALE and stale.source["sha"] == old_head
    new = job_of(jobs, rig, feature_id, pr, new_head, supersede=job.job_id)   # already ended: no abort is needed
    assert new.supersedes == job.job_id and local_head(rig, feature_id) == new_head


def test_no_integration_stage_starts_ahead_of_a_due_revision_agent(rig: PubRig):
    _number, task_id, feature_id, _pr, _head = noted(rig)
    config = rig.coord.config

    def pending(cfg: Any = config) -> str:
        return feature_work_pending(rig.store, cfg, time.time())
    assert pending() == ""                                                 # a published feature waits for its merge
    agent(rig, task_id)
    ask(rig, feature_id)
    step(rig)                                                              # the repair step re-opened the task
    assert task_id in pending() and "Feature Jobs first" in pending()
    off = dataclasses.replace(config, github=dataclasses.replace(config.github, revision=GitHubRevisionConfig()))
    assert pending(off) == ""                                              # switched off: that agent never starts
    assert rig.coord.run_task(task_id).state is TaskState.VERIFIED
    assert pending() == ""
    step(rig)
    assert last(rig, feature_id)["status"] == "completed" and pending() == ""
