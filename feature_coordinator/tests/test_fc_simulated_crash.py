"""Issue #111 (F5): the contract and the identity of the fault-injection exception `SimulatedCrash`.

A fault-injection point raises `SimulatedCrash` to simulate a process that dies right after a remote write succeeded and
before the local state recorded it. A real process death is not an error a handler can absorb, so the exception must
pass through every `except Exception` handler between the fault point and the code that injected it. Therefore it
derives directly from `BaseException`, is no `Exception` and stays outside the `CoordinatorError` hierarchy.

Every production module that raises or catches it must bind the one canonical class, or a handler would miss another
module's faults. The test modules keep importing it from `issue_sync` (Issue #111's exclusion), which only works while
`issue_sync.SimulatedCrash` is that canonical class.
"""

from __future__ import annotations

import importlib

import pytest

from feature_coordinator import issue_sync
from feature_coordinator.errors import CoordinatorError
from feature_coordinator.issue_sync import SimulatedCrash

# The production modules that import SimulatedCrash: they raise it at a fault-injection point, or catch it by name
# (live_projects, live_test). issue_sync, which defines it before the move and imports it after, is checked separately.
CONSUMERS = ("intake_poll", "integration_inspect", "integration_intake", "integration_review", "integration_validate",
             "integration_worker", "live_projects", "live_test", "project_sync", "publish", "repair", "revalidate",
             "review", "subscription_ledger")


def test_simulated_crash_derives_directly_from_base_exception() -> None:
    """The contract: a direct BaseException subclass, no Exception, outside the CoordinatorError hierarchy."""
    assert SimulatedCrash.__bases__ == (BaseException,)
    assert not issubclass(SimulatedCrash, Exception)
    assert not issubclass(SimulatedCrash, CoordinatorError)
    assert not issubclass(CoordinatorError, SimulatedCrash)


def test_simulated_crash_propagates_through_an_except_exception_handler() -> None:
    """A synthetic raise passes an `except Exception` handler unchanged, as a simulated process death must."""
    handled: list[BaseException] = []

    def guarded() -> None:
        try:
            raise SimulatedCrash("synthetic-fault-point")
        except Exception as exc:  # pylint: disable=broad-exception-caught  # the handler it must pass through
            handled.append(exc)

    with pytest.raises(SimulatedCrash) as caught:
        guarded()
    assert caught.value.args == ("synthetic-fault-point",)
    assert not handled


def test_issue_sync_simulated_crash_is_the_canonical_class() -> None:
    """Issue #111's compatibility rule: `issue_sync.SimulatedCrash` is the canonical class (`errors.SimulatedCrash`
    after the move), so the test modules that import it from issue_sync keep the same class."""
    assert issue_sync.SimulatedCrash is SimulatedCrash


@pytest.mark.parametrize("module", CONSUMERS)
def test_every_production_consumer_binds_the_canonical_class(module: str) -> None:
    """Each consumer's `SimulatedCrash` is the canonical class, so its handlers catch every module's faults."""
    assert importlib.import_module(f"feature_coordinator.{module}").SimulatedCrash is SimulatedCrash
