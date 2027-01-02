"""`python -m feature_coordinator runners` (Issue #145): the diagnostic command with fake claude and codex CLIs. It
writes each role's example files into the role's directory and starts no agent session."""

# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import stat
from pathlib import Path

import pytest
import yaml

from feature_coordinator.cli import EXAMPLE_CONFIG, main as cli_main
from feature_coordinator.demo import init_demo_repo

from fc_helpers import install_fake_agent

pytestmark = pytest.mark.usefixtures("needs_bwrap", "fake_home")  # its exit status includes bubblewrap's

# The roles of the example configuration that are enabled, and the files their CLI needs (`automation` is disabled).
CLAUDE, CODEX = {"claude-settings.json", "prompt.txt"}, {"prompt.txt"}
FILES = {"backend": CLAUDE, "cli": CLAUDE, "frontend": CODEX, "coordination": CLAUDE}
ASKED = {"--version", "--help", "exec --help", "auth status --json", "login status"}  # never a session


class Runners:
    """The command on a disposable repository, and what it left behind."""

    def __init__(self, root: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.root, self.state, self.capsys = root, root / "state", capsys
        init_demo_repo(root / "repo")
        config = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
        assert {role for role, settings in config["roles"].items() if settings.get("enabled", True)} == set(FILES)
        for name in ("claude", "codex"):        # each call is noted, then answered by the fake CLI
            agent, noted = install_fake_agent(root / "agents", name), root / "noted" / name
            noted.parent.mkdir(exist_ok=True)
            noted.write_text(f'#!/bin/sh\necho "$*" >> "{root / "calls"}"\nexec "{agent}" "$@"\n', encoding="utf-8")
            noted.chmod(0o755)
            config["providers"][name]["executable"] = str(noted)
        (root / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    def run(self, *args: str) -> tuple[int, str, str]:
        status = cli_main(["--repo", str(self.root / "repo"), "--state-dir", str(self.state),
                           "--project-config", str(self.root / "config.yaml"), "runners", *args])
        assert set((self.root / "calls").read_text(encoding="utf-8").splitlines()) <= ASKED
        return status, *self.capsys.readouterr()

    def plan(self, role: str) -> Path:
        return self.state / "tmp" / f"plan-{role}"

    def assert_planned(self, outcome: tuple[int, str, str]) -> None:
        """Every enabled role was processed: its line, its command, and its files in its own private directory."""
        status, out, err = outcome
        assert (status, err) == (0, ""), out + err
        lines = out.splitlines()
        for role, files in FILES.items():
            at = next(i for i, line in enumerate(lines) if line.startswith(f"{role} ") and ": OK; model" in line)
            assert [line.split()[0] for line in lines[at + 1:at + 3]] == ["authentication:", "argv:"], lines
            assert {path.name for path in self.plan(role).iterdir()} == files
            assert stat.S_IMODE(self.plan(role).stat().st_mode) == 0o700
            if files == CLAUDE:
                assert str(self.plan(role) / "claude-settings.json") in lines[at + 2]
        assert any(line.startswith("automation ") and "role DISABLED" in line for line in lines)
        assert {path.name for path in (self.state / "tmp").iterdir()} == {f"plan-{role}" for role in FILES}


@pytest.fixture
def runners(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Runners:
    return Runners(tmp_path, capsys)


@pytest.mark.parametrize("exists", [False, True], ids=["no-state-directory", "empty-state-directory"])
def test_every_role_is_shown_with_an_empty_state_directory(runners: Runners, exists: bool) -> None:
    if exists:
        runners.state.mkdir(mode=0o700)
    runners.assert_planned(runners.run())
    assert stat.S_IMODE(runners.state.stat().st_mode) == 0o700


def test_it_can_be_repeated_with_the_same_result(runners: Runners) -> None:
    first = runners.run()
    runners.assert_planned(first)
    files = {path: path.read_bytes() for path in (runners.state / "tmp").rglob("*") if path.is_file()}
    assert runners.run() == first
    assert {path: path.read_bytes() for path in (runners.state / "tmp").rglob("*") if path.is_file()} == files


def test_an_existing_role_directory_is_used_as_it_is(runners: Runners) -> None:
    runners.run()
    kept, stale = runners.plan("backend") / "kept.txt", runners.plan("backend") / "prompt.txt"
    kept.write_text("kept", encoding="utf-8")
    written = stale.read_text(encoding="utf-8")
    stale.write_text("old", encoding="utf-8")
    runners.plan("backend").chmod(0o750)
    assert runners.run()[0] == 0
    assert kept.read_text(encoding="utf-8") == "kept" and stale.read_text(encoding="utf-8") == written
    assert stat.S_IMODE(runners.plan("backend").stat().st_mode) == 0o750


def test_an_explicit_scratch_directory_takes_every_file_and_the_state_directory_none(runners: Runners) -> None:
    scratch = runners.root / "scratch"
    scratch.mkdir(mode=0o750)
    status, out, err = runners.run("--scratch", str(scratch))
    assert (status, err) == (0, "") and out.count(" argv: ") == len(FILES)
    assert {path.name for path in scratch.iterdir()} == CLAUDE | CODEX and stat.S_IMODE(scratch.stat().st_mode) == 0o750
    assert not runners.state.exists()


def test_a_scratch_directory_that_does_not_exist_is_not_created(runners: Runners) -> None:
    """Unchanged: --scratch names a directory of the operator's, and a wrong name is an error."""
    missing = runners.root / "missing"
    status, _out, err = runners.run("--scratch", str(missing))
    assert status == 1 and "No such file or directory" in err and not missing.exists()
