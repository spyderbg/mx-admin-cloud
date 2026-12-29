"""W4.6.3 (Issue #53): the merge record of an approved Issue's feature — what the automatic merge asked GitHub to do.

`state/merge/<feature>.json` (kind `merge`, strict, revision-checked). automerge.py writes each request BEFORE it is
sent (write-ahead) and its result afterwards; nothing is ever removed:

    sent       recorded, no result yet: a crash or a lost answer. The next step reads the pull request first
    done       GitHub confirmed it (a merge: with the merge commit)
    uncertain  GitHub may or may not have applied it: like `sent`, the next step reads first
    refused    GitHub, or the last check before the request, refused it: nothing was merged by it

publish.py reads it when a merge is completed: a merge this record asked for must have produced exactly the reviewed
tree on exactly the reviewed base (`merge_problem`); a person's merge is completed as always.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

from .errors import GitOperationError, StateDirError
from .model import utc_now

MERGE_SCHEMA = 1
ACTIONS = ("ready", "merge")
STATUSES = ("sent", "done", "uncertain", "refused")
_RECORD_FIELDS = frozenset({"schema_version", "id", "issue_number", "requests", "mismatch", "updated_at", "revision"})


@dataclass
class MergeRecord:
    """Every request of the automatic merge for one approved Issue's PR (kind `merge`, id = the feature ID)."""

    id: str
    issue_number: int
    requests: list[dict[str, Any]] = field(default_factory=list)
    mismatch: dict[str, Any] | None = None   # {reason, merge, at}: a merge that is not what was reviewed, reported once
    updated_at: str = field(default_factory=utc_now)
    revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        """JSON form."""
        return {**asdict(self), "schema_version": MERGE_SCHEMA}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MergeRecord":
        """Strict: another schema, unknown fields, or a request of an unknown action or status are refused."""
        if data.get("schema_version") != MERGE_SCHEMA:
            raise StateDirError(f"merge record {data.get('id')!r}: unsupported schema {data.get('schema_version')!r}")
        unknown = sorted(set(data) - _RECORD_FIELDS)
        if unknown:
            raise StateDirError(f"merge record {data.get('id')!r} has unknown fields {unknown}")
        record = cls(**{k: v for k, v in data.items() if k != "schema_version"})
        if any(r.get("action") not in ACTIONS or r.get("status") not in STATUSES for r in record.requests):
            raise StateDirError(f"merge record {record.id!r}: a request with an unknown action or status")
        return record

    def of_head(self, action: str, pr: int, head: str) -> list[dict[str, Any]]:
        """The requests of *action* for PR *pr* at exactly *head*, oldest first."""
        return [r for r in self.requests if (r["action"], r["pr"], r["head_sha"]) == (action, pr, head)]


def load_merge(store: Any, feature_id: str) -> MergeRecord | None:
    """The merge record of a feature (None: the coordinator never asked for a merge of it)."""
    raw = store.load_record("merge", feature_id)
    return MergeRecord.from_dict(raw) if raw is not None else None


def requested_merge(store: Any, feature_id: str, pr: int, head: str, merge: str) -> dict[str, Any] | None:
    """The coordinator's own request that produced merge commit *merge* — or may have, when its answer was lost. None:
    a person merged (no request, a refused one, or one GitHub answered with another commit)."""
    record = load_merge(store, feature_id)
    last = (record.of_head("merge", pr, head) if record else [])[-1:]
    if not last or last[0]["status"] == "refused" or last[0].get("merge") not in (None, merge):
        return None
    return last[0]


def merge_problem(git: Any, request: Mapping[str, Any], merge: str) -> str:
    """Why merge commit *merge* is not exactly what was tested, reviewed and authorized ('': it is): its first parent is
    the reviewed base, its second the reviewed head, and its tree the head's. GitHub's merge request names the head but
    not the base, so a `dev` (or a PR base) that moved in the last moment shows here, after the merge."""
    base, head = request["base_sha"], request["head_sha"]
    try:
        first, second = git.rev_parse(f"{merge}^1"), git.rev_parse(f"{merge}^2")
        differs = git.changed_paths(head, merge)
    except GitOperationError as exc:
        return f"the merge commit {merge[:12]} could not be compared with the reviewed head {head[:12]}: {exc}"
    if first != base:
        return (f"the base branch had moved from {base[:12]} to {first[:12]} when GitHub merged: the result "
                f"{merge[:12]} was neither tested nor reviewed as a whole")
    if second != head or differs:
        return f"the merge commit {merge[:12]} is not the reviewed head {head[:12]} (changed paths: {differs[:10]})"
    return ""
