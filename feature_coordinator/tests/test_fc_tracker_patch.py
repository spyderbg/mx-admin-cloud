"""Issue #133: a test that replaces the CLI's tracker reaches every command module, and leaves no fake behind.

`cli_main` imports the command modules when it is first used, and some bind `github_commands._tracker` under their own
name. What goes wrong depends on what the process imported before, so the order is fixed in processes of their own."""

# pylint: disable=missing-function-docstring

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from fc_helpers import REPO_ROOT, TESTS_DIR, child_env, run_py

PACKAGE = REPO_ROOT / "feature_coordinator"
BINDS_AT_IMPORT = re.compile(r"^from \.github_commands import [^\n]*\b_tracker\b", re.MULTILINE)
DIRECT_PATCH = re.compile(r"""setattr\(\s*(?:\w+\.)*github_commands\s*,\s*["']_tracker["']|"""
                          r"""["']feature_coordinator\.\w+\._tracker["']""")

# the order that failed: a patching test makes the first CLI call of the process, then the other groups' CLI tests run
FAILING_ORDER = (
    "test_fc_integration_merge_boundary.py::test_f2_the_cli_without_a_configuration_file_sends_nothing",
    "test_fc_publish.py::test_the_publish_commands",
    "test_fc_issue_planning.py::test_the_planning_commands",
    "test_fc_revalidate.py::test_the_revalidate_command",
)

PATCH_AND_UNDO = """
    import importlib, json, sys
    import pytest
    from feature_coordinator import github_commands
    from fc_helpers import patch_tracker
    for name in json.loads(sys.argv[1]):
        importlib.import_module(name)
    def fake(*_args): raise AssertionError("never called here")
    def holders(value):
        return sorted(name for name, module in list(sys.modules.items()) if name.startswith("feature_coordinator.")
                      and any(held is value for held in vars(module).values()))
    real = github_commands._tracker
    with pytest.MonkeyPatch.context() as patch:
        patch_tracker(patch, fake)
        from feature_coordinator.cli import build_parser
        build_parser()
        during = {"fake": holders(fake), "real": holders(real)}
    print(json.dumps({"during": during, "after": {"fake": holders(fake), "real": holders(real)}}))
"""


def consumers() -> list[str]:
    """The production modules that bind `_tracker` under their own name when they are imported."""
    return sorted(f"feature_coordinator.{path.stem}" for path in PACKAGE.glob("*.py")
                  if BINDS_AT_IMPORT.search(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize("imported_before", [False, True], ids=["imported-while-patched", "imported-before"])
def test_every_consumer_gets_the_fake_and_then_the_real_tracker_back(imported_before: bool) -> None:
    names = consumers()
    assert names  # otherwise this test checks nothing
    done = run_py(PATCH_AND_UNDO, json.dumps(names if imported_before else []))
    assert done.returncode == 0, done.stderr
    found, everyone = json.loads(done.stdout), sorted([*names, "feature_coordinator.github_commands"])
    assert found["during"] == {"fake": everyone, "real": []}
    assert found["after"] == {"fake": [], "real": everyone}


def test_the_cli_tests_pass_right_after_a_test_that_patches_the_tracker(tmp_path: Path) -> None:
    env = {k: v for k, v in child_env().items() if not k.startswith("PYTEST_")}
    done = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           f"--basetemp={tmp_path / 'order'}", *(str(TESTS_DIR / node) for node in FAILING_ORDER)],
                          cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode == 0 and f"{len(FAILING_ORDER)} passed" in done.stdout, done.stdout[-3000:] + done.stderr


def test_no_test_patches_the_tracker_by_hand() -> None:
    found = [path.name for path in sorted(TESTS_DIR.glob("*.py")) if path.name != Path(__file__).name
             and DIRECT_PATCH.search(path.read_text(encoding="utf-8"))]
    assert not found, f"use fc_helpers.patch_tracker instead (Issue #133): {found}"
