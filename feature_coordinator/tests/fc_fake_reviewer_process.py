"""A FAKE reviewer process for the W4.6.1 R2 tests: a real OS process that runs the real `run_exec`
(review_process.py — the request, the tag check, the cancellation, `result.json`) with a scripted reviewer instead
of Claude Code. No model, no network, no CLI.

    python fc_fake_reviewer_process.py RUN_DIR      (environment: FAKE_REVIEW_MODE, FAKE_STATE_DIR, the tag)

Modes: pass | notes | changes | invalid | refused | timeout | unavailable — answer at once; slow:<seconds> — pass
after a while; hang — run until cancelled (SIGTERM or the control file), then report how the CLI ended ("failed",
as a killed CLI would); hang-hard — ignore SIGTERM (only SIGKILL ends it); crash — exit without a result; orphan —
start a tagged child that keeps running (an orphaned CLI), then exit without a result; limit:<epoch> — W4.8.2: fail
as Claude Code did for PR #97 (an exhausted subscription, reset at <epoch>), as ClaudeCodeReviewer reports it.
Issue #104: with FAKE_SHARED=1 the process's configuration activates the shared availability, and the scripted
reviewer keeps ClaudeCodeReviewer's contract — its Gate admits the attempt after the login check (FAKE_IDENTITY: the
verified account), a deferral returns `cancelled` with `details["shared_deferral"]` before anything runs;
limit-crash:<epoch> — the CLI writes PR #97's envelope to the attempt's stdout.jsonl, then the process dies before
anything is recorded; FAKE_UNRECORDED=1 — the shared record cannot be written (busy) while the process runs.
Issue #128: with FAKE_HOLD=1, `hang` and `hang-hard` are held for the test. The reviewer looks once whether it is
cancelled, as always; then it writes `fake-held` and from there on only a signal ends it: nothing that it reads can make
it go away before the test uses it. What ended a held reviewer is in `fake-end`, written before its result.
"""

# pylint: disable=missing-function-docstring

from __future__ import annotations

import dataclasses
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from feature_coordinator.config import default_config
from feature_coordinator.native_backend import SubscriptionCheck
from feature_coordinator.review_process import run_exec
from feature_coordinator.reviewer import ReviewRequest, ReviewResult
from feature_coordinator.subscription_limit import SubscriptionLimit
from feature_coordinator.supervisor import install_termination_handlers, stop_requested


def answer(request: ReviewRequest, verdict: str, findings: list[dict]) -> dict:
    head = re.search(r"Reviewed head: ([0-9a-f]{40})", request.prompt)
    return {"verdict": verdict, "summary": "The export command is added as specified.",
            "head_sha": head.group(1) if head else "", "findings": findings, "limitations": []}


def finding(severity: str) -> dict:
    return {"severity": severity, "file": "cli/src/commands.py", "line_start": 1, "line_end": 1,
            "title": "Name the command list", "explanation": "The list is a bare constant.",
            "recommendation": "Document it."}


class ScriptedReviewer:  # pylint: disable=too-few-public-methods
    """Stands in for ClaudeCodeReviewer inside the real reviewer process."""

    def __init__(self, mode: str) -> None:
        self.mode = mode

    def review(self, request: ReviewRequest) -> ReviewResult:  # pylint: disable=too-many-return-statements,too-many-branches
        mode = self.mode
        details = {"auth": "claude.ai subscription (pro)", "model": "opus"}
        (request.run_dir / "fake-pid").write_text(str(os.getpid()), encoding="utf-8")
        if request.gate is not None:  # Issue #104: ClaudeCodeReviewer's launch boundary
            login = SubscriptionCheck(True, "claude.ai subscription (pro)",
                                      identity=os.environ.get("FAKE_IDENTITY", ""))
            deferral = request.gate.admit(login, request.run_dir, "opus")
            if deferral:
                return ReviewResult("cancelled", error=deferral, details={**details, "shared_deferral": deferral})
        if mode.startswith("limit-crash:"):
            (request.run_dir / "stdout.jsonl").write_text(limit_stream(int(mode.split(":", 1)[1])), encoding="utf-8")
            os._exit(3)  # pylint: disable=protected-access
        if mode.startswith("slow:"):
            deadline = time.monotonic() + float(mode.split(":", 1)[1])
            while time.monotonic() < deadline:
                if stop_requested() or (request.cancelled and request.cancelled()):
                    return ReviewResult("cancelled", error="cancelled", details=details)
                time.sleep(0.05)
            mode = "pass"
        if mode in ("hang", "hang-hard"):
            if mode == "hang-hard":
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            held = False
            while not (mode == "hang" and (stop_requested()
                                           or not held and request.cancelled and request.cancelled())):
                if not held and os.environ.get("FAKE_HOLD") == "1":
                    held = True
                    (request.run_dir / "fake-held").write_text(str(os.getpid()), encoding="utf-8")
                time.sleep(0.05)
            if held:
                (request.run_dir / "fake-end").write_text("signal", encoding="utf-8")
            return ReviewResult("failed", error="Claude Code exited with -15", details=details)
        if mode.startswith("limit:"):
            notice = "You've hit your 5-hour limit · resets 10:50am (Europe/Sofia)"
            limit = SubscriptionLimit(notice, "five_hour", float(mode.split(":", 1)[1]), "cli-epoch",
                                      ("result.api_error", "assistant.api_error"))
            return ReviewResult("failed", error=f"Claude Code reported an error: {notice}", details={
                **details, "exit_code": 1, "duration_seconds": 0.7, "subscription_limit": limit.to_dict()})
        if mode == "crash":
            os._exit(3)  # pylint: disable=protected-access
        if mode == "orphan":
            subprocess.Popen(["sleep", "300"], start_new_session=True,  # pylint: disable=consider-using-with
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os._exit(3)  # pylint: disable=protected-access
        if mode in ("timeout", "unavailable", "refused"):
            return ReviewResult(mode, error=f"the fake reviewer says {mode}", details=details)
        if mode == "invalid":
            return ReviewResult("ok", output={"verdict": "pass"}, details=details)
        verdict, findings = {"pass": ("pass", []), "notes": ("pass_with_notes", [finding("minor")]),
                             "changes": ("request_changes", [finding("major")])}[mode]
        return ReviewResult("ok", output=answer(request, verdict, findings), details=details)


def limit_stream(reset: int) -> str:
    """PR #97's envelope as Claude Code wrote it (init, a rejected rate-limit event, the synthetic error, result)."""
    notice = "You've hit your 5-hour limit · resets 10:50am (Europe/Sofia)"
    info = {"status": "rejected", "resetsAt": reset, "rateLimitType": "five_hour"}
    events = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5", "apiKeySource": "none",
               "tools": ["StructuredOutput"], "mcp_servers": [], "permissionMode": "dontAsk"},
              {"type": "rate_limit_event", "rate_limit_info": info},
              {"type": "assistant", "message": {"model": "<synthetic>", "role": "assistant",
                                                "content": [{"type": "text", "text": notice}]},
               "is_api_error_message": True, "error": "rate_limit", "api_error": "usage_limit_reached",
               "api_error_params": {"rate_limit_info": info}},
              {"type": "result", "subtype": "success", "is_error": True, "result": notice, "permission_denials": [],
               "api_error_status": 429, "api_error": "usage_limit_reached"}]
    return "".join(json.dumps(e) + "\n" for e in events)


def main() -> int:
    install_termination_handlers()
    config = default_config()
    if os.environ.get("FAKE_SHARED") == "1":
        config = dataclasses.replace(config, worker=dataclasses.replace(config.worker, subscription_shared=True))
    if os.environ.get("FAKE_UNRECORDED") == "1":  # the shared record cannot be written now: the result carries it
        from feature_coordinator import component_availability  # pylint: disable=import-outside-toplevel
        from feature_coordinator.errors import LockBusyError  # pylint: disable=import-outside-toplevel

        def busy(*_args: object, **_kwargs: object) -> str:
            raise LockBusyError("coordinator.lock is busy")
        component_availability.observe = busy  # type: ignore[assignment]
    github = config.github
    config = dataclasses.replace(config, github=dataclasses.replace(
        github, intake=dataclasses.replace(github.intake, enabled=True),
        publish=dataclasses.replace(github.publish, enabled=True),
        review=dataclasses.replace(github.review, enabled=True)))
    run_dir = Path(sys.argv[1])
    (run_dir / "fake-env.json").write_text(json.dumps(sorted(os.environ)), encoding="utf-8")
    return run_exec(config, Path(os.environ["FAKE_STATE_DIR"]), run_dir,
                    reviewer=ScriptedReviewer(os.environ.get("FAKE_REVIEW_MODE", "pass")))


if __name__ == "__main__":
    sys.exit(main())
