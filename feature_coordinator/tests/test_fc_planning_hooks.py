"""The planning hooks' cancellation and control throttle (Issue #112, decisions G8-G9).

A stop or pause request cancels a planner run; the control file is read at most once a second; a changed control state
is observed at the one-second boundary; a supervisor stop request is honoured at once, even inside a throttled interval;
and the supplied heartbeat callback is passed through unchanged.

Deterministic: the module's `time` reference is replaced by a fake monotonic clock that moves only when a test moves it,
the supervisor's `stop_requested` by a flag, and the control file lives in a temporary state directory. No real sleeps,
no signals and no processes. Both seams are test-local and restored by monkeypatch.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from feature_coordinator import intake_poll, supervisor
from feature_coordinator.autonomy import write_control
from feature_coordinator.intake_poll import planning_hooks
from feature_coordinator.store import StateStore

T0 = 1000.0


class FakeClock:
    """A monotonic clock that moves only when a test moves it."""

    def __init__(self) -> None:
        """Start at T0."""
        self.now = T0

    def monotonic(self) -> float:
        """The current fake time."""
        return self.now

    def advance_to(self, at: float) -> None:
        """Move the clock to *at* (seconds, on the same scale as T0)."""
        self.now = at


@pytest.fixture(name="rig")
def rig_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A fake clock, a supervisor stop flag and an empty state directory, with both seams patched."""
    clock = FakeClock()
    supervised = {"stop": False}
    monkeypatch.setattr(intake_poll, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(supervisor, "stop_requested", lambda: supervised["stop"])
    state = tmp_path / "state"
    state.mkdir()
    return SimpleNamespace(store=StateStore(state), clock=clock, supervised=supervised)


def hooks_for(rig: SimpleNamespace, heartbeat: Callable[[], Any] = lambda: None) -> dict[str, Any]:
    """The hooks as the Worker builds them (a fresh throttle)."""
    return planning_hooks(rig.store, heartbeat)


def test_the_first_control_read_happens_at_the_first_call(rig: SimpleNamespace) -> None:
    """Nothing is read before the first call, so a request already on disk is honoured by that call."""
    write_control(rig.store, stop="graceful")
    assert hooks_for(rig)["cancelled"]() is True


@pytest.mark.parametrize("request_", [{"stop": "graceful"}, {"stop": "after-current"}, {"pause": True}],
                         ids=["stop-graceful", "stop-after-current", "pause"])
def test_a_stop_or_pause_request_cancels_the_run(rig: SimpleNamespace, request_: dict[str, Any]) -> None:
    """Each operator request in the control file cancels the planner run."""
    write_control(rig.store, **request_)
    assert hooks_for(rig)["cancelled"]() is True


def test_an_idle_control_file_does_not_cancel_the_run(rig: SimpleNamespace) -> None:
    """A cleared request (pause off, stop none) leaves the run alone."""
    write_control(rig.store, pause=False, stop=None)
    assert hooks_for(rig)["cancelled"]() is False


def test_a_control_change_is_not_read_again_before_the_one_second_boundary(rig: SimpleNamespace) -> None:
    """The first read is cached: a request written inside the one-second interval is not seen before it ends."""
    hooks = hooks_for(rig)
    assert hooks["cancelled"]() is False
    write_control(rig.store, stop="graceful")
    for offset in (0.0, 0.5, 0.999):
        rig.clock.advance_to(T0 + offset)
        assert hooks["cancelled"]() is False, f"the cached control state must hold at +{offset} s"


def test_the_changed_control_state_is_observed_at_the_one_second_boundary(rig: SimpleNamespace) -> None:
    """The control file is read again exactly when a full second has passed since the last read."""
    hooks = hooks_for(rig)
    assert hooks["cancelled"]() is False
    write_control(rig.store, pause=True)
    rig.clock.advance_to(T0 + 0.999)
    assert hooks["cancelled"]() is False
    rig.clock.advance_to(T0 + 1.0)
    assert hooks["cancelled"]() is True


def test_a_supervisor_stop_is_honoured_at_once_even_inside_a_throttled_interval(rig: SimpleNamespace) -> None:
    """A SIGTERM-driven stop request cancels the run immediately, although the control file is in its throttle."""
    hooks = hooks_for(rig)
    assert hooks["cancelled"]() is False
    rig.supervised["stop"] = True
    rig.clock.advance_to(T0 + 0.2)
    assert hooks["cancelled"]() is True


def test_a_supervisor_stop_is_honoured_without_any_control_request(rig: SimpleNamespace) -> None:
    """With an empty control file, a supervisor stop request alone cancels the run at the first call."""
    rig.supervised["stop"] = True
    assert hooks_for(rig)["cancelled"]() is True


def test_the_supplied_heartbeat_callback_is_passed_through_unchanged(rig: SimpleNamespace) -> None:
    """The heartbeat is the very callable the caller supplied, and the hooks carry no other key."""
    def beat() -> None:
        """A stand-in heartbeat."""
    hooks = hooks_for(rig, beat)
    assert hooks["heartbeat"] is beat
    assert set(hooks) == {"heartbeat", "cancelled"}
