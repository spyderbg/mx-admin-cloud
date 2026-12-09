"""Issue #104: the durable binding of each covered model run to its verified subscription scope, and the reconciliation
of a run whose trusted limit never reached the shared record — the process that ran the CLI ended (a crash, a kill)
between the CLI's exit and its observation (subscription_ledger.py).

  admitted   `subscription-run-admitted`, appended at the authoritative launch boundary (under the coordinator lock,
             after the admission, before the CLI starts): the component, the holder, the scope of THE RUN'S OWN
             verified identity (never the login of whoever reconciles later), the run directory (relative to the state
             directory), the run's process tag, the requested model ('' : the CLI's default; None: the run directory's
             `native.json` records it), the observation id its limit gets — the same id the run itself uses — and the
             launching process (the one that binds the run and starts its CLI): until the CLI starts no process
             carries the tag, so a rebuild's quiescence check (subscription_ledger.live_runs) judges that process.
  settled    `subscription-run-settled`, appended once the run's outcome reached the shared record (recorded by the
             run, by the component's settlement, or recovered here).
  recover    an admitted run without a settled marker whose tagged processes are all gone: its OWN CLI output (the
             bound run directory's `stdout.jsonl`) is read once with the classifier the run uses
             (launchers.claude_run_limit: only the CLI's own envelope fields; a notice's reset read relative to the
             output's last write, the CLI's report time) after the same session checks (no API key, the requested model
             family; a reviewer's stream offers and uses no operational tool, its empty working directory stays empty).
             A limit becomes the observation the run would have recorded — same id, observed when the CLI wrote it —
             and it ends the holder's probe; then the marker. Idempotent: a duplicate id changes nothing, and the
             acceptance rules never resurrect an observation a successful probe or an operator clear settled. Nothing
             else is inferred: no output, an unreadable or foreign one (another run tag), a failed session check → no
             observation. A run of another state directory or with no recorded run directory is never read.

The caller decides WHEN a run may be reconciled (its component's own outcome first): a task's launch only at its
settlement, never when that settlement found a security, integrity, watchdog or cancellation outcome
(task_availability.settle); a planner run when the planning pass starts; a reviewer run when the review step starts
and its attempt is no longer the one the Worker collects.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .errors import CoordinatorError
from .locks import ProcessIdentity
from .subscription_availability import observation
from .subscription_ledger import observe
from .subscription_limit import LIMIT_DETAIL, TASK_EVIDENCE_EVENT, SubscriptionLimit, scrub
from .subscription_scope import valid_scope
from .supervisor import tagged_processes

ADMITTED_EVENT = "subscription-run-admitted"
SETTLED_EVENT = "subscription-run-settled"


def relative_run(store: Any, run_dir: Any) -> str:
    """*run_dir* relative to the state directory ('' : none, or outside it — such a run is never read back)."""
    if not run_dir:
        return ""
    try:
        return str(Path(run_dir).resolve().relative_to(Path(store.root).resolve()))
    except (OSError, ValueError):
        return ""


def admitted(store: Any, *, component: str, holder: str, scope: str, run: str, tag: Sequence[str],  # pylint: disable=too-many-arguments
             model: str | None, obs_id: str, subject: str, process: Mapping[str, Any] | None = None) -> None:
    """Bind the admitted run (call it under the coordinator lock, right after its admission, in the process that starts
    its CLI: *process*, default this one)."""
    launcher = dict(process) if process is not None else ProcessIdentity.current().to_dict()
    with store.transaction():
        store.append_event(ADMITTED_EVENT, component=component, holder=holder, scope=scope, run=run, tag=list(tag),
                           model=model, observation=obs_id, subject=scrub(subject, 200), process=launcher)


def settled(store: Any, holder: str, run: str, outcome: str, *, observation_id: str = "", by: str = "run") -> None:
    """Mark the run's outcome as recorded in the shared record."""
    with store.transaction():
        store.append_event(SETTLED_EVENT, holder=holder, run=run, outcome=outcome, observation=observation_id,
                           recorded_by=by)


def unsettled(events: Iterable[Mapping[str, Any]], accept: Callable[[Mapping[str, Any]], bool]) -> list[dict[str, Any]]:
    """The admitted runs *accept* selects that have no settled marker (oldest first)."""
    runs: dict[tuple[str, str], dict[str, Any]] = {}
    done: set[tuple[str, str]] = set()
    for event in events:
        key = (str(event.get("holder") or ""), str(event.get("run") or ""))
        if event.get("kind") == ADMITTED_EVENT and accept(event):
            runs[key] = dict(event)
        elif event.get("kind") == SETTLED_EVENT:
            done.add(key)
    return [event for key, event in runs.items() if key not in done]


def running(event: Mapping[str, Any], tagged: Callable[[str, str], list[int]] = tagged_processes) -> bool:
    """A process carrying the run's tag lives (its CLI may still write its output)."""
    tag = event.get("tag") or []
    return len(tag) == 2 and bool(tag[1]) and bool(tagged(str(tag[0]), str(tag[1])))


def _model(run_dir: Path, event: Mapping[str, Any]) -> str | None:
    """The requested model ('' : the CLI's default); None when the run directory does not bind this run."""
    if event.get("model") is not None:
        return str(event["model"])
    try:
        native = json.loads((run_dir / "native.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tag = event.get("tag") or ["", ""]
    if not isinstance(native, dict) or native.get("run_tag") != tag[1]:
        return None  # another run's directory (or a rewritten one): never this run's evidence
    model = str(native.get("model") or "")
    return "" if model == "CLI default" else model


def run_limit(store: Any, event: Mapping[str, Any]) -> tuple[SubscriptionLimit, float] | None:
    """The trusted limit the bound run's own CLI reported, and when it reported it (None: none, or not provable)."""
    from .launchers import claude_run_limit  # pylint: disable=import-outside-toplevel
    from .native_backend import claude_session_problems  # pylint: disable=import-outside-toplevel
    run = str(event.get("run") or "")
    if not run or Path(run).is_absolute() or ".." in Path(run).parts:
        return None
    run_dir = Path(store.root) / run
    stdout = run_dir / "stdout.jsonl"
    model = _model(run_dir, event)
    try:
        if model is None or stdout.is_symlink() or not stdout.is_file():
            return None
        observed = stdout.stat().st_mtime
    except OSError:
        return None
    if claude_session_problems(stdout, model)[0]:
        return None
    if event.get("component") == "review":
        from .reviewer import stream_problems  # pylint: disable=import-outside-toplevel
        work = run_dir / "empty"
        if stream_problems(stdout, structured=True) or (work.is_dir() and any(work.iterdir())):
            return None
    limit = SubscriptionLimit.from_dict(claude_run_limit(stdout))
    return (limit, observed) if limit is not None else None


def recover(store: Any, config: Any, event: Mapping[str, Any], *, now: float) -> str:
    """Reconcile one admitted, unsettled run whose processes are gone (see the module docstring): `limit` (observed or
    a duplicate), `none` (no provable limit) — both marked settled — or `unrecorded` (the record could not be written:
    no marker, the next reconciliation tries again; admission fails closed meanwhile)."""
    found = run_limit(store, event)
    holder, run, obs_id = str(event["holder"]), str(event["run"]), str(event.get("observation") or "")
    try:
        if found is None or not obs_id:
            settled(store, holder, run, "none", by="recovery")
            return "none"
        limit, observed = found
        obs = observation(limit, min(observed, now), obs_id=obs_id, component=str(event["component"]),
                          interval_seconds=config.worker.subscription_recheck_interval_seconds,
                          subject=str(event.get("subject") or ""), recorded_by="recovery")
        observe(store, str(event["scope"]), obs, now=now, holder=holder)
        settled(store, holder, run, "limit", observation_id=obs_id, by="recovery")
    except (CoordinatorError, ValueError, KeyError):
        return "unrecorded"
    return "limit"


def recover_runs(store: Any, config: Any, *, now: float, accept: Callable[[Mapping[str, Any]], bool],
                 tagged: Callable[[str, str], list[int]] = tagged_processes) -> dict[str, str]:
    """Reconcile every admitted, unsettled run *accept* selects whose processes are gone: {holder: outcome}."""
    done = {}
    for event in unsettled(store.events(), accept):
        if not running(event, tagged):
            done[str(event["holder"])] = recover(store, config, event, now=now)
    return done


# -- rebuild (subscription_ledger.rebuild): component evidence ---------------------------------------------------

def run_evidence(store: Any, events: Sequence[Mapping[str, Any]], *, interval_seconds: float,
                 now: float) -> list[tuple[str, dict[str, Any], str]]:
    """The component evidence a rebuild may add — (scope, observation, holder) — only what is reliably BOUND to a
    verified scope and an observation id, never inferred from arbitrary output:
      * a task run's Issue #100 evidence event that carries the scope, the observation id and the observed time the
        run itself recorded (the original identity, timestamp and reset timing);
      * every admitted run (`subscription-run-admitted`: planner, reviewer and task runs) whose OWN bound CLI output
        proves a limit (`run_limit`: the same session checks and classifier as the crash-gap recovery; the CLI's report
        time), under the id the run itself uses.
    The holder lets the rebuilt record end that run's probe with its own limit; the acceptance rules decide the rest."""
    holders = {str(e.get("observation")): str(e.get("holder") or "") for e in events
               if e.get("kind") == ADMITTED_EVENT and e.get("observation")}
    found: list[tuple[str, dict[str, Any], str]] = []
    for event in events:
        obs_id, scope = str(event.get("observation") or ""), event.get("scope")
        if not obs_id or not valid_scope(scope):
            continue
        try:
            if event.get("kind") == TASK_EVIDENCE_EVENT:
                limit, observed = SubscriptionLimit.from_dict(event.get(LIMIT_DETAIL)), event.get("observed_epoch")
                if limit is None or not isinstance(observed, (int, float)) or isinstance(observed, bool):
                    continue
                holder = holders.get(obs_id, "")
                found.append((str(scope), observation(
                    limit, float(observed), obs_id=obs_id, component="task", interval_seconds=interval_seconds,
                    subject=f"{event.get('task')} ({holder.rpartition(':')[2] or 'rebuilt'})", recorded_by="rebuild"),
                    holder))
            elif event.get("kind") == ADMITTED_EVENT:
                proven = run_limit(store, event)
                if proven is not None:
                    found.append((str(scope), observation(
                        proven[0], min(proven[1], now), obs_id=obs_id, component=str(event.get("component")),
                        interval_seconds=interval_seconds, subject=str(event.get("subject") or ""),
                        recorded_by="rebuild"), str(event.get("holder") or "")))
        except (CoordinatorError, KeyError, TypeError, ValueError):
            continue
    return found
