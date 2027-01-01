"""Issue #155: every new feature starts from the `dev` that is on `origin` at its activation, whether or not the
automatic merge is enabled, and no local work is changed: commits, tracked changes, untracked and ignored files.

In-process tests on disposable repositories: a bare repository is `origin`, a second clone is the person who merges.
An activation that cannot proceed is deferred with its reason, leaves no branch behind, and succeeds at a later poll.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

from feature_coordinator.cli import main as cli_main
from feature_coordinator.errors import GitOperationError
from feature_coordinator.gitops import GitCoordinator
from feature_coordinator.intake import load_intake
from feature_coordinator.model import FeatureState

from fc_helpers import ensure_origin, git
from test_fc_intake import Rig

USER = ("-c", "user.name=Operator", "-c", "user.email=operator@example.invalid", "-c", "commit.gpgsign=false")
TRACKED = "cli/src/commands.py"  # a file of the demo repository


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    git(repo, "add", "--force", *files)
    git(repo, *USER, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


class BaseRig(Rig):
    """The intake rig, its `origin`, and one approved Issue that is ready to be planned and activated."""

    def __init__(self, repo: Path, state: Path) -> None:
        super().__init__(repo, state)
        assert not self.config.github.merge.enabled  # the point of the Issue: the automatic merge is off
        self.bare = ensure_origin(repo)
        number = self.issue()
        self.approve(number)
        self.feature_id = f"issue-{number}"
        self.branch = f"feature/{self.feature_id}"

    def merged(self, files: dict[str, str] | None = None) -> str:
        """Somebody merges into `dev` on origin; the checkout hears nothing of it. Returns the new tip."""
        work = self.repo.parent / "person"
        if work.exists():
            shutil.rmtree(work)
        subprocess.run(["git", "clone", "-q", str(self.bare), str(work)], check=True)
        count = git(work, "rev-list", "--count", "HEAD").strip()
        sha = commit(work, files or {f"docs/merged-{count}.md": "merged\n"}, "Merged on GitHub")
        git(work, "push", "-q", "origin", "dev")
        return sha

    def local(self) -> dict[str, str]:
        """Everything of the checkout that an activation which is deferred must leave alone."""
        files = {str(p.relative_to(self.repo)): p.read_bytes().hex() for p in sorted(self.repo.rglob("*"))
                 if p.is_file() and ".git" not in p.relative_to(self.repo).parts}
        return {**files, "HEAD": git(self.repo, "symbolic-ref", "HEAD"), "stash": git(self.repo, "stash", "list"),
                "branches": git(self.repo, "for-each-ref", "refs/heads"),
                "status": git(self.repo, "status", "--porcelain", "--ignored", "--untracked-files=all")}

    def deferred(self, *reasons: str) -> str:
        """One poll defers the activation for *reasons* and changes nothing in the checkout."""
        before = self.local()
        report = self.poll()
        assert not report.activated and len(report.deferred) == 1, report
        line = next(text for text in report.lines() if text.startswith("deferred: "))  # what the Worker logs
        assert f"{self.feature_id}: activation deferred" in line
        assert all(reason in line for reason in reasons), line
        assert self.local() == before and self.branch not in before["branches"]
        feature, record = self.store.load_feature(self.feature_id), load_intake(self.store, self.feature_id)
        assert feature.state is FeatureState.PLANNED and not feature.base_sha
        assert record is not None and record.activation_error in report.deferred[0]
        return line

    def activated(self, tip: str) -> None:
        """One poll activates the feature, and it starts from exactly *tip*."""
        dev = git(self.repo, "rev-parse", "dev")
        report = self.poll()
        assert report.ok and report.activated == [self.feature_id], report
        assert self.store.load_feature(self.feature_id).base_sha == tip
        assert git(self.repo, "rev-parse", "HEAD").strip() == tip
        assert git(self.repo, "branch", "--show-current").strip() == self.branch
        assert git(self.repo, "rev-parse", "dev") == dev  # the local `dev` is nobody's business here
        record = load_intake(self.store, self.feature_id)
        assert record is not None and record.activation_error == ""


@pytest.fixture
def rig(repo: Path, state_dir: Path) -> BaseRig:
    return BaseRig(repo, state_dir)


# -- the base is the remote's, whatever the local `dev` is -----------------------------------------------------------

@pytest.mark.parametrize("behind, ahead", [(False, False), (True, False), (False, True), (True, True)],
                         ids=["equal", "stale", "ahead", "diverged"])
def test_the_feature_starts_from_the_remote_tip(rig: BaseRig, behind: bool, ahead: bool) -> None:
    tip = rig.merged() if behind else git(rig.bare, "rev-parse", "dev").strip()
    mine = commit(rig.repo, {"docs/mine.md": "not pushed\n"}, "Local work") if ahead else ""
    local = git(rig.repo, "rev-parse", "dev").strip()
    assert (local == tip) is not (behind or ahead)
    rig.activated(tip)
    if ahead:  # the local commit stays where it is, and is not a part of the feature
        assert git(rig.repo, "rev-parse", "dev").strip() == mine
        assert git(rig.repo, "show", "dev:docs/mine.md") == "not pushed\n"
        assert not (rig.repo / "docs/mine.md").exists()


def test_it_also_starts_there_from_the_branch_of_the_previous_feature(rig: BaseRig) -> None:
    git(rig.repo, "switch", "-q", "-c", "feature/previous")  # where the Worker leaves the checkout after a merge
    done = commit(rig.repo, {"docs/previous.md": "done\n"}, "The previous feature")
    rig.activated(rig.merged())
    assert git(rig.repo, "rev-parse", "feature/previous").strip() == done


# -- local work --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("staged", [False, True], ids=["unstaged", "staged"])
def test_a_tracked_change_defers_the_activation(rig: BaseRig, staged: bool) -> None:
    rig.merged()
    (rig.repo / TRACKED).write_text("# work in progress\n", encoding="utf-8")
    if staged:
        git(rig.repo, "add", TRACKED)
    rig.deferred("uncommitted tracked changes")
    git(rig.repo, "restore", "--staged", "--worktree", TRACKED)  # the person's decision, not the coordinator's
    rig.activated(rig.merged())  # from the tip of this attempt, not of the deferred one


def flags(rig: BaseRig) -> str:
    return git(rig.repo, "ls-files", "-v")


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
@pytest.mark.parametrize("merged", [TRACKED, "docs/other.md"], ids=["the-base-changes-it", "the-base-does-not"])
@pytest.mark.parametrize("text", ["# hidden work\n", None], ids=["modified", "deleted"])
def test_a_tracked_change_hidden_from_git_status_defers(rig: BaseRig, flag: str, merged: str, text: str | None) -> None:
    """Review finding R2: also when the new base does not touch that file, so that Git itself would not refuse."""
    path = rig.repo / TRACKED
    original = path.read_bytes()
    git(rig.repo, "update-index", flag, TRACKED)
    if text is None:
        path.unlink()
    else:
        path.write_text(text, encoding="utf-8")
    assert git(rig.repo, "status", "--porcelain") == ""  # Git shows nothing
    rig.merged({merged: "# merged\n"})
    marked = flags(rig)
    rig.deferred("git status hides", TRACKED)
    assert flags(rig) == marked and not list(rig.coord.git.tmp_dir.glob("git-hidden-*"))
    path.write_bytes(original)  # and the person clears the mark: Git itself does not refresh a marked entry
    git(rig.repo, "update-index", flag.replace("--", "--no-", 1), TRACKED)
    rig.activated(rig.merged())


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_an_unchanged_file_with_such_a_flag_does_not_matter(rig: BaseRig, flag: str) -> None:
    git(rig.repo, "update-index", flag, TRACKED)
    (rig.repo / TRACKED).touch()  # a new time, the same content
    marked = flags(rig)
    rig.activated(rig.merged())
    assert set(marked.splitlines()) < set(flags(rig).splitlines())  # the flag is still set


def ignore(rig: BaseRig, *patterns: str) -> None:
    (rig.repo / ".git/info/exclude").write_text("".join(f"{p}\n" for p in patterns), encoding="utf-8")


def test_untracked_and_ignored_files_that_do_not_collide_stay(rig: BaseRig) -> None:
    ignore(rig, "*.env", "build/")
    files = {"notes.txt": "mine", "docs/draft.md": "mine too", "app.env": "SECRET=1", "build/out.bin": "cache"}
    for rel, text in files.items():
        (rig.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (rig.repo / rel).write_text(text, encoding="utf-8")
    rig.activated(rig.merged())
    assert {rel: (rig.repo / rel).read_text(encoding="utf-8") for rel in files} == files


@pytest.mark.parametrize("mine, theirs, ignored", [
    ("docs/new.md", "docs/new.md", False),
    ("local.env", "local.env", True),  # a plain `git switch` overwrites this one without a word
    ("build/out.bin", "build/out.bin", True),
    ("build/out.bin", "build", True),
], ids=["untracked", "ignored", "ignored-directory", "a-file-in-place-of-the-directory"])
def test_a_colliding_file_defers_the_activation_until_it_is_moved(rig: BaseRig, mine: str, theirs: str,
                                                                  ignored: bool) -> None:
    if ignored:
        ignore(rig, "*.env", "build/")
    path = rig.repo / mine
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("mine\n", encoding="utf-8")
    tip = rig.merged({theirs: "theirs\n"})
    first = rig.deferred("git switch", "untracked", theirs)
    assert rig.deferred() == first  # a repeated attempt: the same reason, never "already exists"
    assert len(rig.events("intake-activation-deferred")) == 1  # recorded once
    path.rename(rig.repo.parent / "moved-away")
    if theirs != mine:
        path.parent.rmdir()
    rig.activated(tip)
    assert (rig.repo / theirs).read_text(encoding="utf-8") == "theirs\n"


# -- the fetch ---------------------------------------------------------------------------------------------------------

def test_a_failed_fetch_defers_and_never_uses_the_local_dev(rig: BaseRig) -> None:
    rig.merged()
    away = rig.bare.with_name("unreachable.git")
    rig.bare.rename(away)
    rig.deferred("git fetch origin dev failed")
    rig.deferred("git fetch origin dev failed")
    away.rename(rig.bare)
    rig.activated(rig.merged())


def test_a_last_fetched_dev_is_not_used_either(rig: BaseRig) -> None:
    rig.merged()
    git(rig.repo, "fetch", "-q", "origin")  # origin/dev and FETCH_HEAD name a commit: an older answer, not this one
    git(rig.bare, "update-ref", "-d", "refs/heads/dev")
    rig.deferred("git fetch origin dev failed")


def test_a_checkout_without_an_origin_defers(rig: BaseRig) -> None:
    git(rig.repo, "remote", "remove", "origin")
    rig.deferred("git fetch origin dev failed")


def test_the_worker_logs_the_reason_and_tries_again(rig: BaseRig) -> None:
    away = rig.bare.with_name("unreachable.git")
    rig.bare.rename(away)

    def polls() -> int:
        return sum("intake: deferred:" in line and "git fetch origin dev failed" in line for line in rig.out)
    assert rig.service(until=lambda _s: polls() >= 2).run() == 0 and polls() >= 2, rig.out
    assert [e["error"] for e in rig.events("intake-activation-deferred")] and not rig.events("intake-activated")
    away.rename(rig.bare)
    tip = rig.merged()
    assert rig.service(until=lambda _s: bool(rig.events("intake-activated"))).run() == 0
    assert rig.store.load_feature(rig.feature_id).base_sha == tip


# -- the operator's own `activate` -------------------------------------------------------------------------------------

def test_the_activate_command_uses_the_remote_too(repo: Path, tmp_path: Path,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    bare, stale = ensure_origin(repo), git(repo, "rev-parse", "dev").strip()
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"slug": "mine", "title": "Mine", "tasks": [
        {"key": "a", "role": "backend", "title": "A"}]}), encoding="utf-8")
    base = ["--repo", str(repo), "--state-dir", str(tmp_path / "cli-state")]
    assert cli_main([*base, "plan", str(spec), "--apply"]) == 0
    work = tmp_path / "person"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    tip = commit(work, {"docs/merged.md": "merged\n"}, "Merged on GitHub")
    git(work, "push", "-q", "origin", "dev")
    away = bare.with_name("unreachable.git")
    bare.rename(away)
    assert cli_main([*base, "activate", "mine", "--apply"]) == 1
    assert "git fetch origin dev failed" in capsys.readouterr().err
    assert git(repo, "branch", "--list", "feature/*") == ""
    away.rename(bare)
    assert cli_main([*base, "activate", "mine", "--apply"]) == 0
    assert "from dev as fetched from origin" in capsys.readouterr().out
    assert git(repo, "rev-parse", "feature/mine").strip() == tip and git(repo, "rev-parse", "dev").strip() == stale


# -- the branch is created by the switch, or not at all ---------------------------------------------------------------

def at_the_switch(monkeypatch: pytest.MonkeyPatch, action: Callable[[], Any]) -> None:
    """Run *action* in the instant before the coordinator's `git switch`."""
    real = GitCoordinator._git  # pylint: disable=protected-access

    def spy(self: GitCoordinator, *args: str, **kwargs: Any) -> str:
        if args[0] == "switch":
            action()
        return real(self, *args, **kwargs)
    monkeypatch.setattr(GitCoordinator, "_git", spy)


def test_a_branch_checked_out_in_another_worktree_survives_a_refused_switch(
        rig: BaseRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review finding R1: somebody checks the branch out in a linked worktree before the switch is refused."""
    (rig.repo / "docs").mkdir(exist_ok=True)
    (rig.repo / "docs/new.md").write_text("mine\n", encoding="utf-8")
    tip, other = rig.merged({"docs/new.md": "theirs\n"}), rig.repo.parent / "linked"
    at_the_switch(monkeypatch, lambda: git(rig.repo, "worktree", "add", "-q", "-B", rig.branch, str(other), tip))
    assert "activation deferred" in rig.poll().deferred[0]
    assert git(rig.repo, "rev-parse", rig.branch).strip() == tip == git(other, "rev-parse", "HEAD").strip()
    assert git(other, "status", "--porcelain") == "" == git(rig.repo, "status", "--porcelain", "--untracked-files=no")
    assert git(rig.repo, "branch", "--show-current").strip() == "dev"
    assert (rig.repo / "docs/new.md").read_text(encoding="utf-8") == "mine\n"


def test_no_branch_exists_before_the_switch(rig: BaseRig, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted() -> None:
        assert not rig.coord.git.branch_exists("feature/new")
        raise KeyboardInterrupt
    at_the_switch(monkeypatch, interrupted)
    before = rig.local()
    with pytest.raises(KeyboardInterrupt):
        rig.coord.git.create_feature_branch("feature/new", "dev")
    assert rig.local() == before


@pytest.mark.parametrize("linked", [False, True], ids=["here", "in-a-linked-worktree"])
def test_an_existing_branch_is_left_alone(rig: BaseRig, linked: bool) -> None:
    git(rig.repo, "branch", "feature/new")
    if linked:
        git(rig.repo, "worktree", "add", "-q", str(rig.repo.parent / "linked"), "feature/new")
    rig.merged()
    tip, before = rig.coord.git.fetch_branch("dev"), rig.local()
    with pytest.raises(GitOperationError, match="already exists"):
        rig.coord.git.create_feature_branch("feature/new", tip)
    assert rig.local() == before


def test_a_branch_name_that_cannot_be_created_changes_no_file(rig: BaseRig) -> None:
    """`git switch -c` alone would update the files and the index first, and only then fail to create the branch."""
    git(rig.repo, "branch", "feature")  # refs/heads/feature is a file: no refs/heads/feature/<name> beside it
    rig.merged({TRACKED: "# merged\n"})
    before = rig.local()
    assert "cannot lock ref" in rig.poll().deferred[0]
    assert rig.local() == before
    git(rig.repo, "branch", "-m", "feature", "renamed")
    rig.activated(rig.merged())
