"""Issue #134, review of PR #135 (R4, R6): one `integration review` command as a process of its own.

It is a new Python process (Issue #143: never a fork of the test process, which may have other threads). It gets the
rig's configuration and test doubles, and builds its own store, its own locks and its own reviewer process: two of them
are two independent commands, and the kernel is all they share. They are synchronized through a pipe (`go`) and marks
(files), never by time. What a test patches in its own process does not reach a command: what one is to do differently
is an option of it (Faults)."""

# pylint: disable=redefined-outer-name

from __future__ import annotations

import contextlib
import errno
import json
import os
import pickle
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from feature_coordinator import integration_intake
from feature_coordinator.integration_review_process import TERMINATION_RECORD, Termination
from feature_coordinator.review_process import REVIEW_TAG_ENV
from feature_coordinator.supervisor import install_termination_handlers, kill_tagged, stop_requested, tagged_processes

from fc_helpers import REPO_ROOT, TESTS_DIR, git
from fc_integration_rig import Rig, as_github
from fc_integration_worker_rig import wait_for
from test_fc_integration_review import Launcher, of_kind, reviewer

START = "import sys; sys.path[:0] = sys.argv[1:3]; import fc_integration_review_commands as it; it.main(*sys.argv[3:])"


@dataclass(frozen=True)
class Faults:
    """What a command does differently. *hold*: the fault point where it stops until `go`. *lost*: the signals it sends
    never arrive. *stopping*: it leaves the mark `stopping` right before each signal it sends; "hang": and stays there.
    *breakable*: it cannot write its termination record any more once `break_record` was called."""

    hold: str = ""
    lost: bool = False
    stopping: str = ""
    breakable: bool = False


class Marks:
    """Files that tell the other process how far this one is."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def leave(self, name: str, text: str = "") -> None:
        """Leave a mark (complete when it appears)."""
        draft = self.folder / f".{name}"
        draft.write_text(text, encoding="utf-8")
        draft.replace(self.folder / name)

    def seen(self, name: str) -> bool:
        """Whether the mark *name* is there."""
        return (self.folder / name).exists()


def arm(faults: Faults, marks: Marks) -> None:
    """In the command's process: its signals and the writes of its record, as *faults* wants them."""
    kill, send = os.kill, signal.pidfd_send_signal

    def arrives(number: int) -> bool:
        if number and faults.stopping:
            marks.leave("stopping")
            if faults.stopping == "hang":
                time.sleep(600)
        return not (number and faults.lost)

    def killed(pid: int, number: int) -> None:
        if arrives(number):
            kill(pid, number)

    def sent(descriptor: int, number: int, *rest: Any) -> None:
        if arrives(number):
            send(descriptor, number, *rest)
    os.kill, signal.pidfd_send_signal = killed, sent  # type: ignore[assignment]
    if faults.breakable:
        write, overwrite = Path.write_text, Termination._overwrite  # pylint: disable=protected-access

        def write_text(path: Path, *args: Any, **kwargs: Any) -> int:
            if TERMINATION_RECORD in str(path) and marks.seen("broken"):
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
            return write(path, *args, **kwargs)
        Path.write_text = write_text  # type: ignore[method-assign,assignment]
        Termination._overwrite = lambda record, text: (  # type: ignore[method-assign]  # pylint: disable=protected-access
            not marks.seen("broken") and overwrite(record, text))


def main(folder: str, gate: str) -> None:
    """The command's process."""
    install_termination_handlers()
    code, marks = 70, Marks(Path(folder))
    try:
        order = pickle.loads((marks.folder / "order").read_bytes())
        rig = Rig(order["repo"], order["state"], order["key"], config=order["config"], client=order["client"])
        integration_intake.github_repository_of = as_github(git(rig.repo, "remote", "get-url", "origin").strip())
        faults = order["faults"]
        arm(faults, marks)
        command = reviewer(rig, Launcher(rig.state, *order["modes"], env=order["env"]), stop=stop_requested)
        real = command.process.fault

        def fault(name: str) -> None:
            if name == faults.hold:
                marks.leave("held", name)
                os.read(int(gate), 1)
            real(name)
        command._fault = command.process.fault = fault  # type: ignore[method-assign]  # pylint: disable=protected-access
        report = command.run(order["job"], apply=True)
        marks.leave("report", json.dumps(report.to_dict(), default=str))
        code = 0
    except BaseException as exc:  # pylint: disable=broad-exception-caught
        marks.leave("error", repr(exc))
    finally:
        os._exit(code)  # pylint: disable=protected-access  # (it waits for no process that it started)


class Command:
    """`integration review --job JOB --apply` in its own process, with the given Faults."""

    def __init__(self, rig: Any, job_id: str, launcher: Any, **faults: Any) -> None:
        self.rig, self.job_id, folder = rig, job_id, rig.state.parent / f"command-{job_id}"
        while folder.exists():                    # a later command of the same job
            folder = folder.with_name(folder.name + "-next")
        folder.mkdir()
        self.marks = Marks(folder)
        assert launcher.before is None, "a function of the test cannot run in another process"
        (folder / "order").write_bytes(pickle.dumps({
            "repo": rig.repo, "state": rig.state, "key": rig.key, "config": rig.config, "client": rig.client,
            "modes": launcher.modes, "env": launcher.env, "job": job_id, "faults": Faults(**faults)}))
        gate, self._go = os.pipe()
        with open(folder / "output", "wb") as output:
            self.process = subprocess.Popen(  # pylint: disable=consider-using-with
                [sys.executable, "-B", "-c", START, str(REPO_ROOT), str(TESTS_DIR), str(folder), str(gate)],
                pass_fds=[gate], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
        os.close(gate)

    def seen(self, name: str) -> bool:
        """Whether the command left the mark *name*."""
        return self.marks.seen(name)

    def until(self, name: str) -> None:
        """Wait for the mark *name*; a command that failed, or ended without it, fails the test."""
        self.reaches(lambda: self.seen(name), f"`{name}`")

    def reaches(self, condition: Callable[[], Any], what: str) -> None:
        """Wait until the command got as far as *condition*; one that ended before that fails the test at once."""
        wait_for(lambda: self.process.poll() is not None or condition(), 60)
        assert condition(), f"the command ended ({self.process.returncode}) before {what}: " + " ".join(
            (self.marks.folder / file).read_text(encoding="utf-8") for file in ("error", "output")
            if self.seen(file))

    def reviewing(self, ready: Callable[[str, Path], bool], mode: str) -> None:
        """Wait until the reviewer of its job's last attempt is *ready*."""
        def found() -> bool:
            attempts = of_kind(self.rig, self.job_id, "review-attempt")
            return bool(attempts) and ready(mode, Path(attempts[-1]["run_dir"]))
        self.reaches(found, f"its reviewer was ready ({mode})")

    def go(self) -> None:
        """Let a held command go on."""
        os.close(self._go)
        self._go = -1

    def break_record(self) -> None:
        """From now on it cannot write its termination record (*breakable*)."""
        self.marks.leave("broken")

    def signal(self, number: int) -> None:
        """Send it a signal."""
        assert self.process.poll() is None, f"the command has ended already ({self.process.returncode})"
        os.kill(self.process.pid, number)

    def wait(self) -> int:
        """Reap it; its exit status."""
        return self.process.wait()

    def report(self) -> dict[str, Any]:
        """What it reported, once it has ended."""
        self.wait()
        self.until("report")
        return json.loads((self.marks.folder / "report").read_text(encoding="utf-8"))

    def reviewers(self) -> list[int]:
        """The live reviewer processes of the job."""
        return [pid for attempt in of_kind(self.rig, self.job_id, "review-attempt")
                for pid in tagged_processes(REVIEW_TAG_ENV, attempt["tag"])]

    def cleanup(self) -> None:
        """End it, whatever it is doing."""
        if self._go >= 0:
            self.go()
        with contextlib.suppress(OSError):
            self.process.kill()
        self.wait()


@pytest.fixture
def commands(rrig: Any) -> Iterator[Callable[..., Command]]:
    """commands(job, launcher, hold=...) starts a Command; all are ended, with their reviewers, after the test."""
    made: list[Command] = []

    def start(job_id: str, launcher: Any, **options: Any) -> Command:
        made.append(Command(rrig, job_id, launcher, **options))
        return made[-1]
    yield start
    for command in made:
        command.cleanup()
    for job in rrig.jobs.list():
        for entry in of_kind(rrig, job.job_id, "review-attempt"):
            if Path(entry["run_dir"]).exists():
                Path(entry["run_dir"]).chmod(0o755)
            kill_tagged(REVIEW_TAG_ENV, entry["tag"])
