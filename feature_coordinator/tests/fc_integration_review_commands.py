"""Issue #134, review of PR #135 (R4, R6): one `integration review` command as a process of its own.

It is a fork of the test process, so it has the rig's test doubles, but its own store, its own locks and its own
reviewer process: two of them are two independent commands, and the kernel is all they share. They are synchronized
through a pipe (`go`) and marks (files), never by time."""

# pylint: disable=redefined-outer-name

from __future__ import annotations

import contextlib
import json
import os
import signal
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from feature_coordinator.review_process import REVIEW_TAG_ENV
from feature_coordinator.supervisor import install_termination_handlers, kill_tagged, stop_requested, tagged_processes

from fc_integration_worker_rig import wait_for
from test_fc_integration_review import of_kind, reviewer


class Command:
    """`integration review --job JOB --apply` in its own process. *hold*: the fault point where it stops until `go`."""

    def __init__(self, rig: Any, job_id: str, launcher: Any, *, hold: str = "") -> None:
        self.rig, self.job_id, self.marks = rig, job_id, rig.state.parent / f"command-{job_id}"
        while self.marks.exists():                # a later command of the same job
            self.marks = self.marks.with_name(self.marks.name + "-next")
        self.marks.mkdir()
        gate, self._go = os.pipe()
        self.pid = os.fork()
        if self.pid == 0:
            code = 70
            try:
                os.close(self._go)
                install_termination_handlers()
                command = reviewer(rig, launcher, stop=stop_requested)
                real = command.process.fault

                def fault(name: str) -> None:
                    if name == hold:
                        self.mark("held", name)
                        os.read(gate, 1)
                    real(name)
                command._fault = command.process.fault = fault  # pylint: disable=protected-access
                report = command.run(job_id, apply=True)
                self.mark("report", json.dumps(report.to_dict(), default=str))
                code = 0
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                self.mark("error", repr(exc))
            finally:
                os._exit(code)  # pylint: disable=protected-access
        os.close(gate)

    def mark(self, name: str, text: str) -> None:
        """Leave a mark (complete when it appears)."""
        draft = self.marks / f".{name}"
        draft.write_text(text, encoding="utf-8")
        draft.replace(self.marks / name)

    def seen(self, name: str) -> bool:
        """Whether the mark *name* is there."""
        return (self.marks / name).exists()

    def until(self, name: str) -> None:
        """Wait for the mark *name*; a command that failed fails the test."""
        wait_for(lambda: self.seen(name) or self.seen("error"), 60)
        assert self.seen(name), (self.marks / "error").read_text(encoding="utf-8")

    def go(self) -> None:
        """Let a held command go on."""
        os.close(self._go)
        self._go = -1

    def signal(self, number: int) -> None:
        """Send it a signal."""
        os.kill(self.pid, number)

    def wait(self) -> int:
        """Reap it; its exit status."""
        pid, self.pid = self.pid, 0
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) if pid else 0

    def report(self) -> dict[str, Any]:
        """What it reported, once it has ended."""
        self.wait()
        self.until("report")
        return json.loads((self.marks / "report").read_text(encoding="utf-8"))

    def reviewers(self) -> list[int]:
        """The live reviewer processes of the job."""
        return [pid for attempt in of_kind(self.rig, self.job_id, "review-attempt")
                for pid in tagged_processes(REVIEW_TAG_ENV, attempt["tag"])]

    def cleanup(self) -> None:
        """End it, whatever it is doing."""
        if self._go >= 0:
            self.go()
        if self.pid:
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGKILL)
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
