"""W4.8.2: recognize an exhausted Claude Code subscription — from what the Claude Code CLI itself wrote, never from
model text, the PR diff or the prompt — and decide when the next request may be made.

Recognition (`claude_stream_limit`). Claude Code reports a subscription usage limit (seen live 2026-11-29, Claude
Code 2.1.332, a claude.ai Max subscription, the AI review of PR #97) in its stream-json output as:

  * a `rate_limit_event` whose `rate_limit_info.status` is `rejected`, with `resetsAt` (epoch seconds) and
    `rateLimitType` (e.g. `five_hour`);
  * a SYNTHETIC assistant message (`message.model` `<synthetic>`, `is_api_error_message: true`, `error:
    "rate_limit"`, `api_error: "usage_limit_reached"`) whose text is the notice, e.g. "You've hit your 5-hour
    limit · resets 10:50am (Europe/Sofia)";
  * the final `result` event with `is_error: true`, `api_error: "usage_limit_reached"`, `api_error_status: 429` and
    the same notice as its `result`.

Every one of these markers is a field of the CLI's own event envelope. The model writes only message content, so a
diff or prompt that makes the model SAY "You've hit your limit" leaves `is_error` false, `api_error` absent and the
message's model real, and it is never recognized. A limit is recognized only when the final `result` event is an
error (`is_error: true`) and either

  1. that event, or a synthetic API-error assistant message, carries `api_error: "usage_limit_reached"`; or
  2. (older CLIs without `api_error`) the result's text is the CLI's notice ("You've hit your … limit") AND it is
     corroborated by a `rejected` rate-limit event or by a synthetic assistant message with that same text.

Anything else — an authentication error (`authentication_error`, 401), a transient API rate limit
(`rate_limit_error` without `usage_limit_reached`), an overloaded or unreachable API, a timeout, an invalid answer —
is not a subscription limit: the caller's existing handling applies unchanged.

The reset time, most reliable first: `resetsAt` of a rejected rate-limit event (or of the error's
`api_error_params.rate_limit_info`), else the notice's "resets 10:50am (Europe/Sofia)" read in that IANA time zone
relative to when the CLI reported it (`parse_reset_text`: the next such wall-clock time, so a reset after midnight
is tomorrow; a time in a daylight-saving gap or fold resolves to the LATER instant). A notice whose time has just
passed (within an hour: a rounded display) or cannot be read is ambiguous: no reset time, and the caller waits a
conservative recheck interval instead (`retry_at`).

Pure functions and a value type; nothing here reads files, the clock or the network, or writes a record. The AI
review (review.py) and the Feature Planner (Issue #96, intake_plan.py) use the same classifier and the same wait
schedule (`next_wait`); each keeps its own lifecycle state and budget. Task execution (Issue #100) uses the same
classifier: the Claude Code task runner records its verdict for a failed run (launchers.claude_run_limit), the
workflow records it with the launch (`TASK_EVIDENCE_EVENT`), and autonomy.classify turns it into the W4 task
policy's existing subscription outcome (its own timing and budget, unchanged).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .github_api import redact_secrets, sanitize

LIMIT_API_ERRORS = frozenset({"usage_limit_reached"})   # the CLI's code for an exhausted subscription
LIMIT_DETAIL = "subscription_limit"  # a run result's details key: SubscriptionLimit.to_dict()
TASK_EVIDENCE_EVENT = "subscription-evidence"  # Issue #100: what a task's Claude Code CLI run reported (workflow)
RESET_MARGIN_SECONDS = 60          # a request is made this long after the reported reset, never at the boundary
MIN_RECHECK_SECONDS = 60           # never recheck an exhausted subscription more often than this
_EPOCH_RANGE = (1_000_000_000, 10_000_000_000)
_SYNTHETIC_MODEL = "<synthetic>"

_NOTICE = re.compile(r"^\s*You(?:'|’)ve hit your (?P<what>[\w .-]{0,40}?)\s*limit\b", re.IGNORECASE)
_RESETS = re.compile(
    r"\bresets\s+(?:(?P<month>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]\.?m\.?)?\s*"
    r"\((?P<zone>[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+){0,2})\)", re.IGNORECASE)
_MONTHS = {name: number for number, names in enumerate(
    (("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",), ("jun", "june"),
     ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
     ("dec", "december")), start=1) for name in names}
_SOURCES = ("cli-epoch", "cli-text", "")


@dataclass(frozen=True)
class SubscriptionLimit:
    """A recognized subscription limit: the CLI's notice, the limit's kind, and its reset time when reliable."""

    message: str                 # the CLI's own notice, scrubbed and short ("You've hit your 5-hour limit · …")
    limit_type: str = ""         # the CLI's rateLimitType (five_hour, seven_day, …) or '' when not reported
    reset_at: float | None = None  # epoch seconds — only when reliable (see the module docstring)
    reset_source: str = ""       # cli-epoch | cli-text | '' (no reliable reset time)
    evidence: tuple[str, ...] = ()  # which CLI fields recognized it (diagnostics)

    def to_dict(self) -> dict[str, Any]:
        """JSON form (a reviewer result's `details["subscription_limit"]`)."""
        return {"message": self.message, "limit_type": self.limit_type, "reset_at": self.reset_at,
                "reset_source": self.reset_source, "evidence": list(self.evidence)}

    @classmethod
    def from_dict(cls, data: Any) -> "SubscriptionLimit | None":
        """Strict inverse of to_dict: anything malformed is None (not a recognized limit)."""
        if not isinstance(data, Mapping) or set(data) != {"message", "limit_type", "reset_at", "reset_source",
                                                         "evidence"}:
            return None
        reset, source, evidence = data["reset_at"], data["reset_source"], data["evidence"]
        if not isinstance(data["message"], str) or not isinstance(data["limit_type"], str) \
                or source not in _SOURCES or not isinstance(evidence, list) \
                or not all(isinstance(e, str) for e in evidence):
            return None
        if reset is not None and (isinstance(reset, bool) or not isinstance(reset, (int, float))
                                  or not _EPOCH_RANGE[0] < reset < _EPOCH_RANGE[1]):
            return None
        if (reset is None) != (source == ""):
            return None
        return cls(scrub(data["message"]), scrub(data["limit_type"], 40), float(reset) if reset is not None else None,
                   source, tuple(scrub(e, 80) for e in evidence[:8]))


def scrub(text: Any, limit: int = 300) -> str:
    """Secrets, control sequences and length (autonomy.scrub's rule)."""
    return sanitize(redact_secrets(str(text)), limit)


def _epoch_value(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if _EPOCH_RANGE[0] < value < _EPOCH_RANGE[1] else None


def _stamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(event: Mapping[str, Any]) -> str:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return "\n".join(str(item.get("text") or "") for item in (content if isinstance(content, list) else ())
                     if isinstance(item, dict) and item.get("type") == "text")


def _synthetic_error(event: Mapping[str, Any]) -> bool:
    """A CLI-generated API-error message (never model output: the CLI sets these envelope fields itself)."""
    message = event.get("message")
    return event.get("type") == "assistant" and event.get("is_api_error_message") is True \
        and isinstance(message, dict) and message.get("model") == _SYNTHETIC_MODEL


def _limit_info(event: Mapping[str, Any]) -> Mapping[str, Any]:
    if event.get("type") == "rate_limit_event":
        info = event.get("rate_limit_info")
    else:
        params = event.get("api_error_params")
        info = params.get("rate_limit_info") if isinstance(params, dict) else None
    return info if isinstance(info, dict) else {}


def claude_stream_limit(events: Iterable[Mapping[str, Any]], *, observed_at: float) -> SubscriptionLimit | None:
    """The subscription limit Claude Code reported in its stream-json *events* (None: none was reported).
    *observed_at*: when the run ended (epoch), for a notice whose time has no date (see the module docstring)."""
    events = [e for e in events if isinstance(e, Mapping)]
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if result is None or result.get("is_error") is not True:
        return None
    synthetic = [e for e in events if _synthetic_error(e)]
    rejected = [e for e in events if e.get("type") == "rate_limit_event" and _limit_info(e).get("status") == "rejected"]
    notice = str(result.get("result") or "")
    evidence = []
    if result.get("api_error") in LIMIT_API_ERRORS:
        evidence.append("result.api_error")
    if any(e.get("api_error") in LIMIT_API_ERRORS for e in synthetic):
        evidence.append("assistant.api_error")
    if not evidence and _NOTICE.match(notice):
        if rejected:
            evidence.append("result.text+rate_limit_event")
        if any(_text(e).strip() == notice.strip() for e in synthetic):
            evidence.append("result.text+synthetic_message")
    if not evidence:
        return None
    if not _NOTICE.match(notice):
        notice = next((_text(e) for e in synthetic if _NOTICE.match(_text(e))), notice)
    infos = [_limit_info(e) for e in [*rejected, *synthetic, result]]
    epochs = [v for v in (_epoch_value(i.get("resetsAt")) for i in infos if i.get("status") in (None, "rejected"))
              if v is not None]
    limit_type = next((str(i["rateLimitType"]) for i in infos if isinstance(i.get("rateLimitType"), str)), "")
    if epochs:
        reset, source = max(epochs), "cli-epoch"   # several windows: the later reset (never too early)
    else:
        seen = next((s for s in (_stamp(e.get("timestamp")) for e in synthetic) if s is not None), observed_at)
        reset = parse_reset_text(notice, seen)
        source = "cli-text" if reset is not None else ""
    return SubscriptionLimit(scrub(notice), scrub(limit_type, 40), reset, source, tuple(evidence))


def _wall_instant(day: date, hour: int, minute: int, zone: ZoneInfo) -> float:
    """The epoch of a local wall-clock time; in a daylight-saving gap or fold, the LATER of the two readings."""
    readings = [datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=fold).timestamp()
                for fold in (0, 1)]
    return max(readings)


def parse_reset_text(text: str, observed_at: float) -> float | None:  # pylint: disable=too-many-return-statements
    """The reset instant of a CLI notice ("… resets 10:50am (Europe/Sofia)", "… resets Dec 2, 9am (UTC)") relative
    to *observed_at*, or None when it is missing or ambiguous (see the module docstring)."""
    match = _RESETS.search(text or "")
    if match is None:
        return None
    try:
        zone = ZoneInfo(match["zone"])
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    hour, minute = int(match["hour"]), int(match["minute"] or 0)
    ampm = (match["ampm"] or "").replace(".", "").lower()
    if minute > 59 or (ampm and not 1 <= hour <= 12) or (not ampm and hour > 23):
        return None
    if ampm:
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    now = datetime.fromtimestamp(observed_at, timezone.utc).astimezone(zone)
    if match["month"]:
        month = _MONTHS.get(match["month"].lower())
        if month is None:
            return None
        candidates = []
        for year in (now.year, now.year + 1):
            try:
                candidates.append(_wall_instant(date(year, month, int(match["day"])), hour, minute, zone))
            except ValueError:
                return None
        reset = next((c for c in candidates if c > observed_at - 3600), None)
    else:
        today = _wall_instant(now.date(), hour, minute, zone)
        if observed_at - 3600 < today <= observed_at:
            return None  # just passed: a rounded display, or the clocks disagree — ambiguous
        reset = today if today > observed_at else _wall_instant(now.date() + timedelta(days=1), hour, minute, zone)
    if reset is None or not observed_at < reset <= observed_at + 8 * 86400:
        return None
    return reset


def iso(seconds: float | None) -> str | None:
    """ISO-8601 UTC for an epoch timestamp (as autonomy.iso)."""
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def next_wait(before: Mapping[str, Any] | None, limit: SubscriptionLimit, now: float, *,  # pylint: disable=too-many-arguments
              interval_seconds: float, max_wait_seconds: float, max_rechecks: int,
              where: str, subject: str) -> tuple[dict[str, Any], str]:
    """The next wait after *limit* was reported at *now* (*before*: the previous wait of the same request, if any),
    and why the caller must stop waiting ('' : it waits). Pure; shared by the AI review and the planner.

    Timing (`retry_at`): a reliable reset within *max_wait_seconds*, plus `RESET_MARGIN_SECONDS`; else
    *interval_seconds* (at least `MIN_RECHECK_SECONDS`). Bounds: still exhausted at the last of *max_rechecks*
    rechecks (the first notice, then *max_rechecks* more), or a next request later than *max_wait_seconds* after the
    first notice. *where* names the configuration section in the reason (`github.review`, `github.planning`),
    *subject* what waits ("review", "plan request")."""
    before = before if isinstance(before, Mapping) else {}
    since = float(before.get("since_epoch") or now)
    notices = int(before.get("notices") or 0) + 1
    until, reliable = retry_at(limit.reset_at, now, horizon_seconds=max_wait_seconds,
                               interval_seconds=max(interval_seconds, MIN_RECHECK_SECONDS),
                               margin_seconds=RESET_MARGIN_SECONDS)
    wait = {"since": iso(since), "since_epoch": since, "until": iso(until), "until_epoch": until,
            "reliable": reliable, "reset_at": iso(limit.reset_at), "reset_source": limit.reset_source,
            "limit_type": limit.limit_type, "message": scrub(limit.message), "evidence": list(limit.evidence),
            "notices": notices, "last_at": iso(now), "resumed_at": None}
    problem = ""
    if notices > max_rechecks:
        problem = (f"the subscription was still exhausted after {notices - 1} recheck(s) "
                   f"({where}.subscription_max_rechecks {max_rechecks})")
    elif until - since > max_wait_seconds:
        problem = (f"the next allowed request ({iso(until)}) lies beyond the {subject}'s maximum wait of "
                   f"{max_wait_seconds}s from its first limit notice ({iso(since)})")
    return wait, problem


def retry_at(reset_at: float | None, now: float, *, interval_seconds: float, horizon_seconds: float,
             margin_seconds: float = 0.0) -> tuple[float, bool]:
    """When the next request may be made: (epoch, reliable). A reported reset counts only when it lies in the
    future and within *horizon_seconds* (then plus *margin_seconds*); else a conservative *interval_seconds* from
    *now*. The W4 task policy (autonomy.apply_outcome) and the AI review (review.py) both decide with this."""
    if reset_at is not None and now < reset_at <= now + horizon_seconds:
        return reset_at + margin_seconds, True
    return now + interval_seconds, False
