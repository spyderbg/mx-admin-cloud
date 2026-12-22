"""W4.7 (M4): the reviewer process of one integration review attempt — started, waited for, stopped and collected —
and the process itself (`python -m feature_coordinator integration review-exec RUN_DIR`, internal).

It is the W4.6.1 R2 reviewer process (review_process.py) reused unchanged: the attempt's `request.json` (the prompt,
the answer schema, the changed files and the coordinator's notes), a random process TAG in `FC_REVIEW_RUN` on the
process and on its Claude Code CLI, review_process.run_exec running reviewer.ClaudeCodeReviewer (subscription only, no
tools, no MCP server, an empty working directory, the supervisor's timeout and cancellation) and writing
`result.json` once, atomically. The integration review only adds:

  * where: `<state>/runs/review/<job>/attempt-<tag>/` (under `runs/review/`, so run_exec's location check holds);
  * who may run: `github.integration.enabled`, the configured reviewer eligible, the run directory and tag must be the
    job's OPEN review attempt (an evidence entry recorded BEFORE the process started), and this process's own
    configuration must yield the attempt's recorded reviewer identity (provider, kind, model, `config_sha256`)
    (Codex review of M4, F3) and its CURRENT `github.review.independence` must accept the attempt's recorded
    independence (independence_problem; Codex re-review, finding 1) — anything else writes a `cancelled` result and
    no model request is made. A policy changed while the reviewer runs does not stop it: the waiting side reads the
    configuration again before any decision (integration_review_context.policy_problem);
  * what cancels: a stop signal, or the job leaving IN_REVIEW (an operator abort) — read from the job record at most
    once a second. Never the Worker's `pause`: the production Worker may stay paused while an operator reviews.

The waiting side (AttemptProcess.wait) decides "ours" by the TAG (a recorded PID could be reused) and, for a reviewer
this very command started, also by its process handle: a process just started cannot be found by its tag for a moment
(its environment is not readable while it execs), so a scan without a tagged process ends the attempt only once our own
process has ended (Issue #134). It stops the attempt's processes at the attempt's DEADLINE (timeout + termination grace
+ slack, recorded in the attempt), on a stop signal of the waiting command, or when the job left IN_REVIEW.

A stop (AttemptProcess._stop) is confirmed or it is not, and only a confirmed one lets the attempt be collected:

  * our own process gets SIGTERM first, then every process that carries the tag; at half the budget all get SIGKILL. The
    handle, or the tag and the process's start time, is checked before every signal, which goes through a pidfd;
  * one budget covers all of it (stop_budget). It ends before the termination grace does, after which the Worker kills
    a stage command it stops (integration_slot.stop_stage), so the command can still record what happened. Only a
    command that was itself held up (a slow disk or /proc) goes on longer: it never gives up before SIGKILL was sent
    and had time to work;
  * a process once seen counts until it has ended, whatever a later scan finds; several scans in a row must find nothing
    (a process just started may be missed by one);
  * the stop is on record in the attempt's run directory (Termination) BEFORE the first signal, with its cause and the
    processes seen. Not confirmed: UnconfirmedTermination — no run is recorded, the attempt stays open, and the next
    command finishes the stop first, with the recorded cause, also when this one was killed meanwhile. No integration
    review starts a reviewer while a process of such a stop lives (unresolved_stop). A process that was seen but whose
    tag cannot be read counts, and is never signalled.

AttemptProcess.collect turns the result file into a `review-run` entry, judged with the context the request recorded
(review_result.validate_output / decide) once its run facts are found to be the attempt's reviewer (execution_problem;
else `refused`, the answer unused): a late non-answer is a timeout; no result file is `not-started` when the CLI never
launched (its output file does not exist — no model request was made), `cancelled` when a stop signal ended it and
`interrupted` otherwise. The reviewer process receives the native environment allowlist plus its tag: no GitHub token,
no API key.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import ProjectConfig
from .errors import CoordinatorError
from .integration import IntegrationJobs, JobState
from .integration_review_context import independence_problem, reviewer_identity
from .integration_schema import UNCOUNTED_RUN_STATUSES, clean_text, open_review_attempt, parse_record_time
from .locks import ProcessIdentity
from .model import utc_now
from .native_backend import model_substitution
from .review_config import reviewer_problem
from .review_process import REVIEW_TAG_ENV, attempt_processes, load_context, load_result, process_environment, \
    result_path, run_exec, write_request
from .review_context import ReviewContext
from .review_result import decide, validate_output
from .reviewer import ReviewResult
from .store import atomic_write_json
from .supervisor import stop_requested

REVIEW_SLACK_SECONDS = 120.0     # the reviewer process's start-up and bookkeeping beyond its timeout and grace (R2)
POLL_SECONDS = 0.2
STOP_POLL_SECONDS = 0.05
EMPTY_SCANS = 3                  # scans in a row without a process of the attempt that confirm its end
TERMINATION_RECORD = "termination.json"
STOP_CAUSES = ("deadline", "cancelled", "meanwhile", "orphaned")
STOP_STATES = ("stopping", "unconfirmed", "confirmed")
LAUNCHED_MARKER = "stdout.jsonl"  # ClaudeCodeReviewer's CLI output: it exists once the CLI was started
_DETAIL_KEYS = ("auth", "cli_version", "model", "reported_model", "api_key_source", "exit_code", "duration_seconds")
# start(argv tail, log file name, environment) -> a started CHILD process of this command (worker.cli_spawner) with
# .pid and .poll() (None until it has ended and was reaped: until then its PID cannot be another process's)
Starter = Callable[[list[str], str, Mapping[str, str]], Any]


def attempt_key(job_id: str, attempt: Mapping[str, Any]) -> str:
    """The request/result key of an attempt (review_process: matched together with the attempt number and tag)."""
    return f"{job_id}/{attempt['id']}"


def running_of(attempt: Mapping[str, Any]) -> dict[str, Any]:
    """The R2 `running` shape (review_process) of an attempt: what finds, stops and collects its process. Its process
    identity is not recorded (evidence is immutable): the TAG is the authority for "ours"."""
    return {"attempt": int(str(attempt["id"]).split("-")[1]), "tag": attempt["tag"], "run_dir": attempt["run_dir"],
            "process": None}


def deadline_text(seconds: float) -> str:
    """ISO-8601 UTC, whole seconds, of an epoch timestamp (an attempt's deadline)."""
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_entry(attempt: Mapping[str, Any], status: str, error: str, *, result: ReviewResult | None = None,
              answer: tuple[str, Any, str] | None = None, result_sha: str = "") -> dict[str, Any]:
    """A `review-run` entry for *attempt* (its id and digest are assigned when it is recorded). *answer*: (outcome,
    review_result.Review, digest of the raw answer) of a valid answer (status ok)."""
    ended = utc_now()
    started = parse_record_time(attempt["at"], "at")
    details = {k: (clean_text(v, 200) if isinstance(v, str) else v)
               for k, v in ((result.details if result else {}) or {}).items()
               if k in _DETAIL_KEYS and (v is None or isinstance(v, (str, int, float, bool)))}
    outcome, review, output_sha = answer if answer is not None else (None, None, "")
    return {"kind": "review-run", "id": "", "at": ended, "attempt": attempt["id"], "candidate": attempt["candidate"],
            "head_sha": attempt["head_sha"], "tree_sha": attempt["tree_sha"], "status": status,
            "counted": status not in UNCOUNTED_RUN_STATUSES, "outcome": outcome,
            "verdict": review.verdict if review else None, "summary": review.summary if review else "",
            "findings": review.findings if review else [], "limitations": review.limitations if review else [],
            "output_sha256": output_sha, "result_sha256": result_sha, "error": clean_text(error, 1000),
            "details": details, "started_at": attempt["at"], "ended_at": ended,
            "duration_seconds": round(max(0.0, (parse_record_time(ended, "at") - started).total_seconds()), 1),
            "reasons": []}


class UnconfirmedTermination(CoordinatorError):
    """An attempt was to be stopped and its end is not confirmed: nothing of it is collected, no reviewer starts."""


@dataclass
class Termination:
    """The stop of an attempt's processes, on record in its run directory (module docstring). *processes*: every process
    seen as the attempt's, by its identity."""

    run_dir: Path
    attempt: str
    tag: str
    cause: str
    state: str = "stopping"
    processes: list[ProcessIdentity] = field(default_factory=list)
    requested_at: str = field(default_factory=utc_now)

    @classmethod
    def read(cls, run_dir: Path, tag: str) -> "Termination | None":
        """The stop on record in *run_dir* (None: none was begun). A record that cannot be read, or is not of *tag*,
        says nothing about the end of its processes: UnconfirmedTermination."""
        path = run_dir / TERMINATION_RECORD
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if set(data) != {"schema", "attempt", "tag", "cause", "state", "processes", "requested_at", "updated_at"} \
                    or data["schema"] != 1 or data["tag"] != tag or data["cause"] not in STOP_CAUSES \
                    or data["state"] not in STOP_STATES:
                raise ValueError("not a record of this attempt's stop")
            return cls(run_dir, str(data["attempt"]), tag, data["cause"], data["state"],
                       [ProcessIdentity.from_dict(entry) for entry in data["processes"]], str(data["requested_at"]))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise UnconfirmedTermination(f"the record of its stop, {path}, cannot be read ({clean_text(exc, 200)}): "
                                         "whether its processes have ended is not known") from exc

    def save(self, state: str) -> str:
        """Record *state* atomically; why that failed ('' : it did not). The stop goes on either way. While it goes on
        the record only has to survive this command, so the first signal does not wait for the disk; how it ended is
        written durably."""
        self.state = state
        path, data = self.run_dir / TERMINATION_RECORD, {
            "schema": 1, "attempt": self.attempt, "tag": self.tag, "cause": self.cause, "state": self.state,
            "processes": [identity.to_dict() for identity in self.processes], "requested_at": self.requested_at,
            "updated_at": utc_now()}
        try:
            if state == "stopping":
                draft = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                draft.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                draft.replace(path)
            else:
                atomic_write_json(path, data)
        except OSError as exc:
            return f"; its stop could not be recorded: {clean_text(exc, 200)}"
        return ""

    def add(self, pids: list[int]) -> bool:
        """Remember the processes *pids* by their identity; whether one of them is new."""
        found = [identity for identity in map(ProcessIdentity.of_pid, dict.fromkeys(pids)) if identity is not None]
        new = [identity for identity in found if identity not in self.processes]
        self.processes += new
        return bool(new)

    def living(self) -> list[ProcessIdentity]:
        """The remembered processes that have not ended."""
        return [identity for identity in self.processes if identity.is_alive()]


def stop_budget(grace: float) -> tuple[float, float]:
    """(seconds until SIGKILL, seconds until the stop is given up) of one whole stop. Both follow from the termination
    grace: the Worker kills a stage command *grace* seconds after it told it to stop, and a fifth of that is left to
    record what happened."""
    return min(grace / 2, 5.0), min(grace * 0.8, 8.0)


def unresolved_stop(root: Path) -> str:
    """Why no reviewer may start in the state directory *root* ('' : it may): the stop of an attempt, of ANY job, was
    not confirmed and one of its processes lives, or its record cannot be read. It resolves by itself when they have
    ended."""
    for path in sorted((root / "runs" / "review").glob(f"*/attempt-*/{TERMINATION_RECORD}")):
        run_dir, tag = path.parent, path.parent.name.replace("attempt-", "review-", 1)
        where = f"a review attempt of {run_dir.parent.name} ({run_dir}) was stopped, and its end is not confirmed"
        try:
            stop = Termination.read(run_dir, tag)
        except UnconfirmedTermination as exc:
            return f"{where}: {exc}"
        if stop is None or stop.state == "confirmed":
            continue
        for _scan in range(EMPTY_SCANS):
            left = sorted({*(identity.pid for identity in stop.living()), *attempt_processes({"tag": tag})[1]})
            if left:
                return f"{where}: processes {left} are alive"
            time.sleep(STOP_POLL_SECONDS)
    return ""


class AttemptProcess:  # pylint: disable=too-many-instance-attributes
    """Start, wait for, stop and collect the reviewer process of integration review attempts (module docstring)."""

    def __init__(self, config: ProjectConfig, jobs: IntegrationJobs, *, start: Starter | None,  # pylint: disable=too-many-arguments
                 wall: Callable[[], float], stop: Callable[[], bool], fault: Callable[[str], None],
                 poll_seconds: float = POLL_SECONDS) -> None:
        self.config, self.jobs, self.start = config, jobs, start
        self.wall, self.stop, self.fault, self.poll_seconds = wall, stop, fault, poll_seconds
        self.handles: dict[str, Any] = {}           # tag -> our own reviewer process, until its end is confirmed

    def launch(self, job_id: str, attempt: Mapping[str, Any], context: ReviewContext) -> tuple[Any, str]:
        """Write the attempt's request and start its reviewer process: (handle, '') or (None, why it did not start —
        no model request was made)."""
        running = running_of(attempt)
        write_request(Path(attempt["run_dir"]), key=attempt_key(job_id, attempt), attempt=running["attempt"],
                      tag=attempt["tag"], feature=job_id, context=context,
                      timeout_seconds=self.config.github.review.timeout_seconds)
        self.fault("after-request")
        if self.start is None:
            return None, "no reviewer process can be started here"
        try:
            handle = self.start(["integration", "review-exec", str(attempt["run_dir"])],
                                f"integration-review-{job_id}.{attempt['id']}.log", process_environment(attempt["tag"]))
        except OSError as exc:
            return None, f"the reviewer process could not be started: {exc}"
        self.handles[attempt["tag"]] = handle
        return handle, ""

    def wait(self, job_id: str, attempt: Mapping[str, Any]) -> str | None:
        """Until our own reviewer process (none: a recovered attempt) has ended and no process carries the attempt's
        tag. Its processes are stopped at the attempt's deadline ("deadline"), on a stop signal ("cancelled"), or when
        the job left IN_REVIEW or the attempt is no longer the open one ("meanwhile"); an orphaned CLI (its reviewer
        process ended) is stopped too. None: it ended. A stop already on record is finished first, with its cause.
        UnconfirmedTermination: the processes were to be stopped and their end is not confirmed."""
        running = running_of(attempt)
        begun = Termination.read(Path(attempt["run_dir"]), attempt["tag"])
        if begun is not None:
            return self._stop(running, begun)
        deadline = parse_record_time(attempt["deadline"], "deadline").timestamp()
        checked_at = float("-inf")
        while True:
            handle = self.handles.get(attempt["tag"])
            if handle is not None and handle.poll() is not None:     # reaped: never a zombie that looks alive
                self.handles.pop(attempt["tag"], None)
                handle = None
            state, _pids = attempt_processes(running)
            if state == "gone" and handle is None:
                return None
            why = None
            if state == "orphaned":
                why = "orphaned"
            elif self.wall() >= deadline:
                why = "deadline"
            elif self.stop():
                why = "cancelled"
            elif time.monotonic() - checked_at >= 1.0:
                checked_at = time.monotonic()
                current = self.jobs.load(job_id)
                opened = open_review_attempt(current)
                if current.state is not JobState.IN_REVIEW or opened is None or opened["id"] != attempt["id"]:
                    why = "meanwhile"
            if why is not None:
                return self._stop(running, Termination(Path(attempt["run_dir"]), attempt["id"], attempt["tag"], why))
            self.fault("while-waiting")
            time.sleep(self.poll_seconds)

    def _stop(self, running: Mapping[str, Any], stop: Termination) -> str | None:
        """Stop the attempt's processes and return the cause (None: orphaned) once their end is confirmed, else
        UnconfirmedTermination (module docstring). Our own process is told first: it cancels its CLI and records the
        attempt; the others only once it has ended, or its time is over. Each pass scans again, so a process that
        appears late is found, recorded and stopped too. A handle whose end is not confirmed is kept."""
        kill_after, give_up_after = stop_budget(float(self.config.runtime.terminate_grace_seconds))
        handle, begun = self.handles.get(stop.tag), time.monotonic()
        told: dict[ProcessIdentity, int] = {}
        recorded, empty, killed_at = False, 0, float("inf")
        while True:
            own, tagged = self._own(handle), attempt_processes(running)[1]
            if stop.add(own + tagged) or not recorded:    # BEFORE the first signal, and with every process found later
                stop.save("stopping")
                recorded = True
            living, spent = stop.living(), time.monotonic() - begun
            left = sorted({*own, *tagged, *(identity.pid for identity in living)})
            empty = 0 if left else empty + 1
            if empty == EMPTY_SCANS:
                self.handles.pop(stop.tag, None)
                stop.save("confirmed")
                return None if stop.cause == "orphaned" else stop.cause
            if left and spent >= max(give_up_after, killed_at + (give_up_after - kill_after) / 2):
                raise UnconfirmedTermination(f"it was to be stopped ({stop.cause}), and the end of its processes "
                                             f"{left} is not confirmed{stop.save('unconfirmed')}")
            number = signal.SIGTERM if spent < kill_after else signal.SIGKILL
            for identity in living:
                due = number == signal.SIGKILL or not own or identity.pid in own
                if due and told.get(identity) != number and self._tell(identity, number, handle, running):
                    told[identity] = number
            if number == signal.SIGKILL:
                killed_at = min(killed_at, time.monotonic() - begun)
            time.sleep(STOP_POLL_SECONDS)

    @staticmethod
    def _own(handle: Any) -> list[int]:
        """The PID of our own process while its handle reports it running: a child that was not reaped keeps its PID."""
        return [handle.pid] if handle is not None and handle.poll() is None else []

    def _tell(self, identity: ProcessIdentity, number: int, handle: Any, running: Mapping[str, Any]) -> bool:
        """Send *number* to exactly this process, if it is verified to be ours; False: nothing was sent. The pidfd is
        opened first and the process checked after that, so the signal cannot reach another process with its PID."""
        try:
            descriptor = os.pidfd_open(identity.pid)
        except OSError:
            return False
        try:
            ours = identity.pid in self._own(handle) or identity.pid in attempt_processes(running)[1]
            if not ours or not identity.is_alive():
                return False
            signal.pidfd_send_signal(descriptor, number)
            return True
        except OSError:
            return False
        finally:
            os.close(descriptor)

    def collect(self, job_id: str, attempt: Mapping[str, Any], why: str | None) -> dict[str, Any]:  # pylint: disable=too-many-return-statements
        """The run of a finished attempt from its result file, judged with the context its request recorded — never a
        reviewer run here."""
        running, key, run_dir = running_of(attempt), attempt_key(job_id, attempt), Path(attempt["run_dir"])
        context, result = load_context(key, running), load_result(key, running)
        raw = result_path(run_dir)
        result_sha = hashlib.sha256(raw.read_bytes()).hexdigest() if result is not None and raw.is_file() else ""
        deadline = parse_record_time(attempt["deadline"], "deadline").timestamp()
        overdue = why == "deadline" or (why != "cancelled" and self.wall() >= deadline)   # (cancelled stays cancelled)
        if result is None:
            if not (run_dir / LAUNCHED_MARKER).exists():
                return run_entry(attempt, "not-started", "the reviewer process ended without starting the reviewer "
                                                         "(no model request was made)")
            if why == "cancelled":
                return run_entry(attempt, "cancelled", "the reviewer process was stopped before it answered")
            return run_entry(attempt, "timeout" if overdue else "interrupted",
                             "the reviewer process was stopped at its deadline" if overdue else
                             "the reviewer process ended without a result (it crashed or was killed)")
        if overdue and result.status != "ok":
            result = ReviewResult("timeout", error=f"the reviewer did not answer before the attempt's deadline "
                                                   f"({attempt['deadline']})", details=result.details)
        if context is None or context.input_sha256 != attempt["context"]["input_sha256"]:
            return run_entry(attempt, "failed", "the attempt's request does not match the recorded attempt",
                             result=result, result_sha=result_sha)
        mismatch = execution_problem(attempt["reviewer"], result.details or {}) if result.status == "ok" else ""
        if mismatch:   # never another model's answer under the attempt's reviewer (F3): refused, the answer unused
            return run_entry(attempt, "refused", f"the reviewer run is not the attempt's recorded reviewer "
                                                 f"{shown_identity(attempt['reviewer'])}: {mismatch}; its answer is "
                                                 "not used", result=result, result_sha=result_sha)
        if result.status != "ok":
            return run_entry(attempt, result.status, result.error or result.status, result=result,
                             result_sha=result_sha)
        output_sha = hashlib.sha256(json.dumps(result.output, sort_keys=True, ensure_ascii=False,
                                               default=str).encode("utf-8")).hexdigest()
        review, problems = validate_output(result.output, head_sha=attempt["head_sha"], files=context.files,
                                           max_findings=self.config.github.review.max_findings)
        if review is not None:
            outcome, reason = decide(review, list(attempt["context"]["notes"]))
            if outcome != "ERROR":
                return run_entry(attempt, "ok", "", result=result, answer=(outcome, review, output_sha),
                                 result_sha=result_sha)
            problems = [reason]
        entry = run_entry(attempt, "invalid", "; ".join(problems[:8]), result=result, result_sha=result_sha)
        entry["reasons"] = [clean_text(p) for p in problems[:8]]
        return entry


def shown_identity(reviewer: Mapping[str, Any]) -> str:
    """`provider/kind/model (config <digest prefix>)` of a reviewer identity (integration_review_context)."""
    return (f"{reviewer.get('provider')}/{reviewer.get('kind')}/{reviewer.get('model')} "
            f"(config {str(reviewer.get('config_sha256') or '?')[:12]})")


def execution_problem(reviewer: Mapping[str, Any], details: Mapping[str, Any]) -> str:
    """Why the facts of a finished `ok` reviewer run are not the attempt's recorded *reviewer* ('' : they are) — Codex
    review of M4, F3. The model the reviewer process ran (ClaudeCodeReviewer's `model`: the configured model, or `CLI
    default`) must be the attempt's model, and the model Claude Code reported in its init event must be of that model
    (native_backend.model_substitution, the post-run check the reviewer itself makes). Missing facts never agree."""
    requested = "" if reviewer.get("model") == "default" else str(reviewer.get("model") or "")
    ran, reported = details.get("model"), details.get("reported_model")
    if not isinstance(ran, str) or not ran:
        return "the run does not report which model the reviewer process ran"
    if ran != (requested or "CLI default"):
        return f"the attempt was recorded for model {reviewer.get('model')!r}, but the reviewer process ran {ran!r}"
    if not isinstance(reported, str) or not reported:
        return "the run does not report the model Claude Code used"
    return model_substitution(requested, reported)


# -- the reviewer process (`integration review-exec RUN_DIR`, internal) ---------------------------------------------

def integration_exec(config: ProjectConfig, state_dir: Path, run_dir: Path, *, reviewer: Any = None,  # pylint: disable=too-many-arguments
                     environ: Mapping[str, str] | None = None, echo: Callable[[str], None] = print) -> int:
    """One integration review attempt as a separate reviewer process: review_process.run_exec unchanged, with the
    integration rules of who may run and what cancels (module docstring)."""
    from .store import StateStore  # pylint: disable=import-outside-toplevel
    environ = os.environ if environ is None else environ
    jobs = IntegrationJobs(StateStore(Path(state_dir)))
    try:
        request = json.loads((Path(run_dir) / "request.json").read_text(encoding="utf-8"))
        job_id = str(request.get("feature")) if isinstance(request, dict) else ""
    except (OSError, ValueError):
        job_id = ""
    refusal = "" if config.github.integration.enabled else ("github.integration.enabled is false: the reviewer did "
                                                            "not run")
    refusal = refusal or reviewer_problem(config) or attempt_problem(jobs, job_id, Path(run_dir), environ, config)
    state = {"at": float("-inf"), "stop": False}

    def cancelled() -> bool:
        now = time.monotonic()
        if now - float(state["at"]) >= 1.0:     # the job record is read at most once a second
            state["at"] = now
            state["stop"] = bool(attempt_problem(jobs, job_id, Path(run_dir), environ))
        return stop_requested() or bool(state["stop"])
    return run_exec(config, Path(state_dir), Path(run_dir), reviewer=reviewer, environ=environ, cancelled=cancelled,
                    echo=echo, refusal=refusal)


def attempt_problem(jobs: IntegrationJobs, job_id: str, run_dir: Path, environ: Mapping[str, str],
                    config: ProjectConfig | None = None) -> str:
    """Why *run_dir* is not the open review attempt of the IN_REVIEW job *job_id* with this process's tag ('' : it
    is). With *config* (the reviewer process's own configuration), also why that configuration is not the reviewer the
    attempt recorded (integration_review_context.reviewer_identity: provider, kind, model and their configuration
    digest) — the reviewer runs only as the attempt says (Codex review of M4, F3) — or why its independence policy
    does not accept the attempt's recorded independence (independence_problem: a `require` set after the attempt was
    recorded under `prefer`; Codex re-review, finding 1)."""
    try:
        job = jobs.load(job_id)
    except (CoordinatorError, OSError, ValueError) as exc:
        return f"the attempt's integration job cannot be read: {clean_text(exc, 200)}"
    opened = open_review_attempt(job)
    if job.state is not JobState.IN_REVIEW or opened is None:
        return f"{job_id} is {job.state.value} without an open review attempt: the reviewer did not run"
    if Path(opened["run_dir"]).resolve() != run_dir.resolve() or opened["tag"] != environ.get(REVIEW_TAG_ENV):
        return f"this is not {job_id}'s open review attempt {opened['id']}: the reviewer did not run"
    if config is not None and opened["reviewer"] != reviewer_identity(config):
        return (f"review attempt {opened['id']} was recorded for the reviewer {shown_identity(opened['reviewer'])}, "
                f"but this reviewer process's configuration is {shown_identity(reviewer_identity(config))}: the "
                "reviewer did not run")
    refused = independence_problem(config, opened["independence"]) if config is not None else ""
    return f"review attempt {opened['id']}: {refused}: the reviewer did not run" if refused else ""
