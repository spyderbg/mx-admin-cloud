"""The real GitHub Issues adapter (Phase 4): REST calls through the authenticated GitHub CLI.

Why `gh api`: it uses the operator's existing login (keyring or `GH_TOKEN`), so this code
never requests, reads, stores or prints a token, and it needs no new dependency. Each call is
one `gh api --include` subprocess; the status line and headers it prints give the HTTP status
and the rate-limit headers, so errors are classified exactly as with a plain REST client.

Layers:
  * GhCliTransport — one request: argv, JSON on stdin, deadline (the whole process group is
    killed on timeout), `--include` parsing. Raises only GitHub* errors; messages are
    sanitized (`sanitize`).
  * GitHubClient — the TrackerClient for one repository: retries with exponential backoff for
    idempotent requests, primary/secondary rate-limit handling (Retry-After, X-RateLimit-Reset,
    otherwise at least one minute) bounded by `max_rate_limit_wait_seconds`, pacing between
    writes, bounded pagination, and strict validation of every response (untrusted input).
    Non-idempotent writes (create Issue, create comment) are never blindly retried after an
    ambiguous failure: GitHubUncertainWriteError tells the synchronizer to search first.

Pull requests (W4.3.3, publish.py). Reading is allowed (`list_pull_requests`, `get_pull_request`: every
field an adoption or completion decision uses is validated). Creating is narrowly scoped: refused before
any request unless `github.publish.enabled` is true AND the coordinator authorized exactly this head and
base for one creation (`authorize_pull_request`, called by the publisher after its checks for an
approved GitHub Issue's feature); only Draft PRs from a `feature/` branch, never a merge (no merge
request exists in this client). Any other caller — including the operator-approved Phase 2
`open_pull_request` — is refused, as in Phase 4.

W4.7 M5 — the integration job's two GitHub writes, and nothing else (integration-jobs.md §58–§61).
`create_integration_pull_request` opens ONE non-draft PR from the job's source branch into its base;
`merge_integration_pull_request` merges ONE PR with `merge_method=merge` pinned to the approved head SHA (no squash, no
rebase). Neither takes a grant, token, flag or authorization object from its caller: immediately before the request the
client builds integration_authority.IntegrationWriteAuthority ITSELF from the trust anchors `integration merge` bound to
it once (state directory, checkout, project configuration file; a private binding), and that authority re-derives the
authorization from the persisted job under one configuration snapshot and records the one-shot dispatch (its module
docstring lists the checks). A client without anchors, or any problem, raises IntegrationWriteRefused and NOTHING is
sent. Each write is ONE transmission (no resend after a rate limit or a transport failure; an ambiguous failure raises
GitHubUncertainWriteError and the caller reconciles first), its facts are plain `str`/`int` values, and its destination
is its authorized identity: `integration_route` builds the method and path from the repository and the PR number only
(never from `repo_path`), the boundary compares it with its own before recording anything, and the request core sends
exactly that request. Defence in depth: the transport is private; on the normalized route (query, fragment,
percent-encoding, dot segments, repeated slashes, letter case) a PR merge PUT is refused outside its authorized route, a
PR creation POST outside an authorized integration creation or the publisher's Draft creation, the branch-merge endpoint
always; GraphQL mutations are an allowlist (below). The Feature Publisher's rules above are untouched. (Arbitrary code
running inside the coordinator process can replace this client, the authority or the transport: a different threat
boundary, not one this module claims to close.)

W4.6.3 — the automatic merge of the publisher's own PR (automerge.py), two more narrow writes. Both are refused while
`github.merge.enabled` is false. `mark_feature_pull_request_ready` sends ONE fixed GraphQL document (MARK_READY), which
no other caller can send. `merge_feature_pull_request` sends ONE merge PUT (merge commit, pinned to the head SHA) that
was authorized once, for exactly that PR and head (`authorize_feature_merge`), after it asked its caller a last time
whether the merge is still permitted and then re-read the PR itself: open, not a draft, at that head, into `dev`.
GitHub's merge request cannot name the base commit or the base branch, so a change of either between that read and the
merge is not prevented here; publish.py detects it afterwards (automerge_record.merge_problem).

GraphQL (Phase 4 extension, GitHub Projects): `GitHubClient.graphql()` sends one query or mutation through the same
transport and the same retry, pacing and rate-limit rules. Mutations are an ALLOWLIST of fixed documents (W4.7 M5): a
document that contains `mutation` anywhere is sent only when its SHA-256 is in `_ALLOWED_MUTATIONS` — the seven
github_projects.MUTATIONS documents, character for character (no alias, extra operation, fragment, reformatting or
operation name passes); read-only documents pass. A GraphQL response is HTTP 200 even when it failed, so its `errors`
list is classified like an HTTP status (NOT_FOUND, FORBIDDEN, INSUFFICIENT_SCOPES, RATE_LIMITED, …). Queries are never
paced and never counted as writes.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Mapping, Protocol
from urllib.parse import quote, unquote, urlencode, urlparse

from .config import AUTOMATIC_MERGE_BASE, PER_PAGE, GitHubConfig
from .errors import (
    GitHubAuthError,
    GitHubCliMissingError,
    GitHubError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubResponseError,
    GitHubUncertainWriteError,
    GitHubUnavailableError,
    GitHubValidationError,
    IntegrationWriteRefused,
    PullRequestPolicyError,
)
from .issues import (
    _LOGIN_RE,
    _REF_RE,
    _SHA_RE,
    PullRequest,
    RemoteComment,
    RemoteIssue,
    RemoteIssueEvent,
    _login,
    check_feature_labels,
    check_worker_labels,
    parse_comment,
    parse_issue,
    parse_issue_event,
    parse_pull,
    parse_workflow_run,
)
from .redaction import sanitize

if TYPE_CHECKING:  # pragma: no cover - typing only (a write imports the authority itself, when it is sent)
    from .integration_authority import IntegrationAnchors

API_VERSION = "2022-11-28"
_STATUS_RE = re.compile(r"^HTTP/[0-9.]+ (\d{3})")
_PR_HEAD_RE = re.compile(r"^feature/[a-z0-9][a-z0-9._-]{0,99}$")
_PR_MERGE_ROUTE_RE = re.compile(r"repos/[^/]+/[^/]+/pulls/[^/]+/merge", re.IGNORECASE)
_PR_CREATE_ROUTE_RE = re.compile(r"repos/[^/]+/[^/]+/pulls", re.IGNORECASE)
_BRANCH_MERGE_ROUTE_RE = re.compile(r"repos/[^/]+/[^/]+/merges", re.IGNORECASE)
_ALLOWED_MUTATIONS = frozenset({  # W4.7 M5: SHA-256 of github_projects.MUTATIONS (a test keeps them equal)
    "78564f07962b778589002517553cb34c83383e2f156d069b92116f94745c572a",   # ADD_ITEM
    "35faed0fd3df8a4cee4ef6550782322afa36f0142d93122b5a8abbd07be81f3f",   # SET_VALUE
    "b491b05fe3320c739232df42eac3db227164224ae5d50bc64718fdbe296a4585",   # CLEAR_VALUE
    "1a1dc2326098ba339203b4a948eb3380dc9be04b0b739a6a81d3cc80b727d9c7",   # CREATE_FIELD
    "b0f7a32adab7f7fef89e025b2439066cc71ec26429eb1c4cad8f215c687ebb0c",   # UPDATE_FIELD
    "748654a21b3c07a2f102a1eebb1f70d9ec78aabeb30f7a351e705cd3a708bf73",   # CREATE_VIEW
    "3413c67a05f01e7595457444a33b0a93d92ddc9b78d0b6ef3a49460289a8d88d"})  # UPDATE_VIEW
MARK_READY = ("mutation MarkReady($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
              "{ pullRequest { number isDraft } } }")  # W4.6.3: sent only by mark_feature_pull_request_ready
GH_ENV = {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1", "CLICOLOR": "0",
          "GH_PAGER": "cat", "PAGER": "cat", "GH_SPINNER_DISABLED": "1"}


def _plain(kind: type, **values: Any) -> None:
    """The facts of an integration write are PLAIN values (exactly str / int — no subclass whose comparison or
    conversion could make the request the boundary authorizes differ from the request that is sent)."""
    odd = [name for name, value in values.items() if type(value) is not kind]  # pylint: disable=unidiomatic-typecheck
    if odd:
        raise IntegrationWriteRefused([f"the integration write needs plain {kind.__name__} values: {odd}"])


def _route(path: str) -> str:
    """The route a request path really names, for the guard: no query or fragment, percent-encoding decoded, dot
    segments resolved, repeated and outer slashes removed (`repos/o/r/pulls/9/../101/merge/?x` → `repos/o/r/pulls/101/
    merge`)."""
    return posixpath.normpath("/" + unquote(urlparse(path).path)).strip("/")


@dataclass(frozen=True)
class MergeResponse:
    """GitHub's answer to a successful `PUT /pulls/{n}/merge`: the merge commit it wrote (validated)."""

    merged: bool
    sha: str
    message: str


@dataclass(frozen=True)
class ApiResponse:
    """One HTTP response: status, lower-cased headers and the decoded JSON body (or None)."""

    status: int
    headers: Mapping[str, str]
    data: Any

    @property
    def message(self) -> str:
        """GitHub's error message, sanitized."""
        if isinstance(self.data, dict):
            return sanitize(self.data.get("message", ""))
        return ""


class Transport(Protocol):  # pylint: disable=too-few-public-methods
    """Sends one request; raises GitHubUnavailableError (with `uncertain`) when no response arrived."""

    def request(self, method: str, path: str, body: Any = None) -> ApiResponse:
        """Send *method* *path* with an optional JSON *body*."""


class TransportFailure(GitHubUnavailableError):
    """No HTTP response (timeout, connection failure). `maybe_applied` is True when the request
    may have reached GitHub (a timeout after sending)."""

    def __init__(self, message: str, *, maybe_applied: bool) -> None:
        super().__init__(message)
        self.maybe_applied = maybe_applied


def parse_include(stdout: str) -> tuple[int, dict[str, str], str] | None:
    """(status, headers, body) from `gh api --include` output; None without a status line."""
    lines = stdout.split("\n")
    index = 0
    status: int | None = None
    headers: dict[str, str] = {}
    while index < len(lines) and lines[index].startswith("HTTP/"):
        match = _STATUS_RE.match(lines[index])
        if match is None:
            return None
        status, headers = int(match.group(1)), {}
        index += 1
        while index < len(lines) and lines[index].strip("\r") != "":
            name, _sep, value = lines[index].partition(":")
            headers[name.strip().lower()] = value.strip()
            index += 1
        index += 1
    if status is None:
        return None
    return status, headers, "\n".join(lines[index:])


class GhCliTransport:  # pylint: disable=too-few-public-methods
    """`gh api` as an HTTP transport. Uses the existing gh login; never sees the token."""

    def __init__(self, executable: str = "gh", *, hostname: str = "github.com", timeout: float = 30.0,
                 env: Mapping[str, str] | None = None) -> None:
        self.executable = executable
        self.hostname = hostname
        self.timeout = timeout
        self.env = dict(os.environ if env is None else env)
        self.env.update(GH_ENV)

    def request(self, method: str, path: str, body: Any = None) -> ApiResponse:
        """One request. See the module docstring."""
        argv = [self.executable, "api", "--include", "--method", method, "--hostname", self.hostname,
                "-H", "Accept: application/vnd.github+json", "-H", f"X-GitHub-Api-Version: {API_VERSION}", path]
        payload = None
        if body is not None:
            argv += ["--input", "-"]
            payload = json.dumps(body)
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,  # pylint: disable=consider-using-with
                                    stderr=subprocess.PIPE, text=True, env=self.env, start_new_session=True)
        except FileNotFoundError as exc:
            raise GitHubCliMissingError(f"GitHub CLI {self.executable!r} is not installed") from exc
        except PermissionError as exc:
            raise GitHubCliMissingError(f"GitHub CLI {self.executable!r} is not executable") from exc
        try:
            stdout, stderr = proc.communicate(payload, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            raise TransportFailure(f"{method} {path}: no response within {self.timeout:.0f}s",
                                   maybe_applied=True) from None
        parsed = parse_include(stdout)
        if parsed is None:
            detail = sanitize(stderr or stdout)
            if proc.returncode != 0 and re.search(r"gh auth login|not logged in|authentication", detail, re.I):
                raise GitHubAuthError(f"gh is not authenticated: {detail}")
            # gh reports connection problems before any response; a write may still have been sent.
            raise TransportFailure(f"{method} {path}: gh exited {proc.returncode} without an HTTP response: "
                                   f"{detail}", maybe_applied=method != "GET")
        status, headers, text = parsed
        data = None
        if text.strip():
            try:
                data = json.loads(text)
            except ValueError as exc:
                raise GitHubResponseError(f"{method} {path}: HTTP {status} body is not JSON", status=status) from exc
        return ApiResponse(status, headers, data)


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    proc.communicate()


def _graphql_allowed(query: Any) -> None:
    """A document containing `mutation` ANYWHERE (no mutation without that keyword) is sent only when it IS one of
    the fixed documents (`_ALLOWED_MUTATIONS`); neither the `mutation` flag nor an operation name counts; plain str."""
    if type(query) is not str:  # pylint: disable=unidiomatic-typecheck  # a subclass could answer `in` / `==` falsely
        raise IntegrationWriteRefused(["a GraphQL document must be a plain str"])
    if "mutation" in query.lower() and hashlib.sha256(query.encode("utf-8")).hexdigest() not in _ALLOWED_MUTATIONS:
        raise IntegrationWriteRefused(["a GraphQL mutation is sent only as one of the GitHub Projects sync's fixed "
                                       "documents: no GraphQL merge, pull-request, ref, branch or commit mutation and "
                                       "no unknown one"])


def _operation_name(query: str) -> str:
    match = re.match(r"\s*(query|mutation)\s+([A-Za-z_][A-Za-z0-9_]*)", query)
    return match.group(2) if match else "anonymous"


def _graphql_error(errors: Any) -> tuple[str, str]:
    """(type, sanitized message) of the first GraphQL error."""
    first = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
    kind = first.get("type") or (first.get("extensions") or {}).get("code") or "UNKNOWN"
    return sanitize(kind, 40), sanitize(first.get("message", ""), 240)


def _graphql_exception(operation: str, kind: str, message: str) -> GitHubError:
    text = f"graphql {operation}: {kind}: {message or 'no message'}"
    if kind == "INSUFFICIENT_SCOPES":
        return GitHubPermissionError(f"{text} — the gh login lacks a scope (for projects: `project`); the "
                                     "operator must run `gh auth refresh -s project`", status=403)
    if kind == "FORBIDDEN":
        return GitHubPermissionError(f"{text} — the account lacks this capability", status=403)
    if kind == "NOT_FOUND":
        return GitHubNotFoundError(text, status=404)
    if kind in ("UNPROCESSABLE", "BAD_USER_INPUT", "UNPROCESSABLE_ENTITY", "argumentLiteralsIncompatible",
                "undefinedField", "variableMismatch", "missingRequiredArguments"):
        return GitHubValidationError(text, status=422)
    return GitHubResponseError(text)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class GitHubClient:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """TrackerClient over the GitHub REST API for one repository."""

    live = True

    def __init__(self, transport: Transport, settings: GitHubConfig, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
        self._transport = transport   # private: the client, not its transport, is the API
        self.settings = settings
        self.repo_path = f"repos/{settings.repository}"
        self.sleep = sleep
        self.clock = clock
        self.wall = wall
        self.requests = 0
        self.writes = 0
        self.retries = 0
        self.log: list[str] = []          # "METHOD path -> status" (no bodies, no headers)
        self._last_write = float("-inf")
        self._viewer: str | None = None
        self._authorized: set[tuple[str, str]] = set()  # W4.3.3: (head, base) of the one PR the publisher may open
        self._integration_anchors: IntegrationAnchors | None = None  # W4.7 M5: bound once, by `integration merge`
        self._integration_write: tuple[str, str] | None = None  # the ONE authorized (method, path), for one request
        self._pr_creation = False         # True only inside create_pull_request (the publisher's Draft)
        self._feature_merge: tuple[int, str] | None = None  # W4.6.3: the ONE authorized (PR, head SHA), for one request
        self._marking_ready = False       # True only inside mark_feature_pull_request_ready

    @classmethod
    def from_config(cls, settings: GitHubConfig, **kwargs: Any) -> "GitHubClient":
        """A client using the configured `gh` executable."""
        transport = GhCliTransport(settings.gh_executable, hostname=settings.hostname,
                                   timeout=settings.request_timeout_seconds)
        return cls(transport, settings, **kwargs)

    # -- request core -----------------------------------------------------------

    def _pace(self) -> None:
        wait = self._last_write + self.settings.min_write_interval_seconds - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last_write = self.clock()

    def _backoff(self, attempt: int) -> float:
        return min(self.settings.backoff_base_seconds * (2 ** attempt), self.settings.max_backoff_seconds)

    def _rate_limit_wait(self, resp: ApiResponse, attempt: int) -> float | None:
        """Seconds to wait for a rate-limit response, or None if it is not one."""
        headers = resp.headers
        message = resp.message.lower()
        secondary = "secondary rate limit" in message or "abuse" in message
        primary = headers.get("x-ratelimit-remaining") == "0"
        if resp.status not in (403, 429) or not (resp.status == 429 or secondary or primary
                                                  or "retry-after" in headers):
            return None
        if "retry-after" in headers:
            try:
                return max(float(headers["retry-after"]), 1.0)
            except ValueError:
                pass
        if primary and headers.get("x-ratelimit-reset", "").isdigit():
            return max(int(headers["x-ratelimit-reset"]) - self.wall(), 0) + 1.0
        return 60.0 * (2 ** attempt)  # GitHub: otherwise wait at least one minute, then back off

    def _guard(self, method: str, path: str) -> None:
        """No merge and no PR creation except through the methods made for them (W4.7 M5, defence in depth). While an
        integration write is authorized, the ONE request it was authorized for — exactly that method and path, once —
        is the only one allowed. Otherwise a PR merge PUT is refused, a PR creation POST is refused except inside
        create_pull_request (the publisher's Draft), and GitHub's branch-merge endpoint always. Judged on the
        normalized route (_route: no query string, fragment, encoding, dot segment or trailing slash slips past)."""
        granted, self._integration_write = self._integration_write, None   # consumed by the first request
        if granted is not None:
            if (method, path) != granted:
                raise IntegrationWriteRefused([f"the authorized integration write goes to {granted[0]} {granted[1]}; "
                                               f"nothing else is sent in its place ({method} {sanitize(path, 160)})"])
            return
        route = _route(path)
        if method == "PUT" and _PR_MERGE_ROUTE_RE.fullmatch(route):
            raise IntegrationWriteRefused(["a pull request is merged only through merge_integration_pull_request, "
                                           "on the route its write boundary authorized"])
        if method == "POST" and _BRANCH_MERGE_ROUTE_RE.fullmatch(route):
            raise IntegrationWriteRefused(["the coordinator never merges branches through GitHub's merge endpoint"])
        if method == "POST" and _PR_CREATE_ROUTE_RE.fullmatch(route) and not self._pr_creation:
            raise IntegrationWriteRefused(["a pull request is created only through create_pull_request (the "
                                           "publisher's Draft) or create_integration_pull_request"])

    def _call(self, method: str, path: str, body: Any = None, *, idempotent: bool,  # pylint: disable=too-many-branches,too-many-arguments
              ok: Iterable[int] = (), write: bool | None = None, retry: bool = True) -> ApiResponse:
        """Send with bounded retries. *ok* lists extra statuses returned instead of raised.
        *write* defaults to "not a GET" (a GraphQL query is a POST that writes nothing). *retry* false: one
        transmission only (the integration writes: every transmission needs its own authorization at the write
        boundary, so nothing is resent here after a rate limit or a transport failure)."""
        write = method != "GET" if write is None else write
        self._guard(method, path)
        ok = set(ok)
        attempt = 0
        while True:
            if write:
                self._pace()
            self.requests += 1
            try:
                resp = self._transport.request(method, path, body)
            except TransportFailure as exc:
                self.log.append(f"{method} {path} -> no response")
                if write and not idempotent and exc.maybe_applied:
                    raise GitHubUncertainWriteError(f"{exc} (the write may have been applied)") from exc
                if attempt >= self.settings.max_retries or not retry:
                    raise
                self.retries += 1
                self.sleep(self._backoff(attempt))
                attempt += 1
                continue
            self.log.append(f"{method} {path} -> {resp.status}")
            if write:
                self.writes += 1
            if 200 <= resp.status < 300 or resp.status in ok:
                return resp
            wait = self._rate_limit_wait(resp, attempt)
            if wait is not None:
                # A rate-limited request was rejected, so even a non-idempotent write is safe to resend.
                if wait > self.settings.max_rate_limit_wait_seconds or attempt >= self.settings.max_retries \
                        or not retry:
                    raise GitHubRateLimitError(f"{method} {path}: rate limited (retry after {wait:.0f}s): "
                                               f"{resp.message}", status=resp.status)
                self.retries += 1
                self.sleep(wait)
                attempt += 1
                continue
            if resp.status >= 500:
                if write and not idempotent:
                    raise GitHubUncertainWriteError(f"{method} {path}: HTTP {resp.status} (the write may have been "
                                                    "applied)", status=resp.status)
                if attempt >= self.settings.max_retries:
                    raise GitHubUnavailableError(f"{method} {path}: HTTP {resp.status} after {attempt + 1} attempts",
                                                 status=resp.status)
                self.retries += 1
                self.sleep(self._backoff(attempt))
                attempt += 1
                continue
            raise self._error(method, path, resp)

    @staticmethod
    def _error(method: str, path: str, resp: ApiResponse) -> GitHubError:
        text = f"{method} {path}: HTTP {resp.status}: {resp.message or 'no message'}"
        if resp.status == 401:
            return GitHubAuthError(f"{text} — the gh login is missing or expired (run `gh auth login`)",
                                   status=401)
        if resp.status == 403:
            return GitHubPermissionError(f"{text} — the account lacks this capability", status=403)
        if resp.status in (404, 410):
            return GitHubNotFoundError(text, status=resp.status)
        if resp.status in (409, 422):
            return GitHubValidationError(text, status=resp.status)
        return GitHubResponseError(text, status=resp.status)

    def _pages(self, path: str, params: Mapping[str, str]) -> list[Any]:
        items: list[Any] = []
        for page in range(1, self.settings.max_pages + 1):
            query = urlencode({**params, "per_page": str(PER_PAGE), "page": str(page)})
            data = self._call("GET", f"{path}?{query}", idempotent=True).data
            if not isinstance(data, list):
                raise GitHubResponseError(f"GET {path}: expected a list")
            items.extend(data)
            if len(data) < PER_PAGE:
                return items
        raise GitHubResponseError(f"GET {path}: more than {self.settings.max_pages} pages; refusing a partial result")

    # -- GraphQL -------------------------------------------------------------------

    def graphql(self, query: str, variables: Mapping[str, Any] | None = None, *, mutation: bool = False,
                idempotent: bool = True) -> dict[str, Any]:
        """The `data` of one GraphQL operation. `errors` raise like the matching HTTP status;
        RATE_LIMITED waits (bounded) and retries. A non-idempotent mutation that may have been
        applied raises GitHubUncertainWriteError, exactly like a REST create."""
        if not (self._marking_ready and query == MARK_READY):
            _graphql_allowed(query)
        body = {"query": query, "variables": dict(variables or {})}
        operation = _operation_name(query)
        attempt = 0
        while True:
            resp = self._call("POST", "graphql", body, idempotent=idempotent or not mutation, write=mutation)
            data = resp.data
            if not isinstance(data, dict):
                raise GitHubResponseError(f"graphql {operation}: response is not an object")
            errors = data.get("errors")
            if errors:
                kind, message = _graphql_error(errors)
                if kind == "RATE_LIMITED":
                    wait = self._rate_limit_wait(ApiResponse(429, resp.headers, None), attempt) or 60.0
                    if wait > self.settings.max_rate_limit_wait_seconds or attempt >= self.settings.max_retries:
                        raise GitHubRateLimitError(f"graphql {operation}: rate limited (retry after {wait:.0f}s)",
                                                   status=429)
                    self.retries += 1
                    self.sleep(wait)
                    attempt += 1
                    continue
                raise _graphql_exception(operation, kind, message)
            payload = data.get("data")
            if not isinstance(payload, dict):
                raise GitHubResponseError(f"graphql {operation}: no data")
            return payload

    # -- identity and capabilities -------------------------------------------------

    def viewer_login(self) -> str:
        """The authenticated account (`GET /user`)."""
        if self._viewer is None:
            self._viewer = _login(self._call("GET", "user", idempotent=True).data, "user")
        return self._viewer

    def token_scopes(self) -> tuple[str, ...] | None:
        """The OAuth scopes GitHub reports for the gh login (the `X-OAuth-Scopes` response header;
        the token itself is never seen). None when GitHub reports none (e.g. a fine-grained token)."""
        header = self._call("GET", "user", idempotent=True).headers.get("x-oauth-scopes")
        if header is None:
            return None
        return tuple(sorted(s.strip() for s in header.split(",") if s.strip()))

    def repository_info(self) -> dict[str, Any]:
        """Validated repository facts needed for Issue coordination."""
        data = self._call("GET", self.repo_path, idempotent=True).data
        if not isinstance(data, dict):
            raise GitHubResponseError("repository: not an object")
        perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
        repo_id = data.get("id")
        return {"full_name": str(data.get("full_name", "")), "private": bool(data.get("private")),
                "id": repo_id if isinstance(repo_id, int) and not isinstance(repo_id, bool) else 0,
                "default_branch": str(data.get("default_branch") or "")[:200],
                "node_id": str(data.get("node_id") or "")[:120],
                "has_issues": bool(data.get("has_issues")), "archived": bool(data.get("archived")),
                "permissions": {k: bool(v) for k, v in perms.items()}}

    def rate_limit(self) -> dict[str, int]:
        """The core rate-limit budget (`GET /rate_limit` does not count against it)."""
        data = self._call("GET", "rate_limit", idempotent=True).data
        core = (data or {}).get("resources", {}).get("core", {}) if isinstance(data, dict) else {}
        return {k: int(core.get(k, 0)) for k in ("limit", "remaining", "reset", "used")}

    def author_permission(self, login: str) -> str:
        """Repository permission of *login*; 'none' when not a collaborator."""
        if not _LOGIN_RE.fullmatch(login):
            return "none"
        resp = self._call("GET", f"{self.repo_path}/collaborators/{quote(login)}/permission", idempotent=True,
                          ok=(404,))
        if resp.status == 404 or not isinstance(resp.data, dict):
            return "none"
        permission = resp.data.get("permission")
        return permission if permission in ("admin", "maintain", "write", "triage", "read", "none") else "none"

    # -- issues ------------------------------------------------------------------

    def get_issue(self, number: int) -> RemoteIssue:
        """`GET /repos/{repo}/issues/{number}`."""
        return parse_issue(self._call("GET", f"{self.repo_path}/issues/{int(number)}", idempotent=True).data)

    def list_issues(self, *, labels: Iterable[str] = (), state: str = "all",
                    creator: str | None = None) -> list[RemoteIssue]:
        """Issues (and PRs, flagged) with every label in *labels*; all pages or an error."""
        params = {"state": state, "sort": "created", "direction": "asc"}
        labels = list(labels)
        if labels:
            params["labels"] = ",".join(labels)
        if creator:
            params["creator"] = creator
        return [parse_issue(item) for item in self._pages(f"{self.repo_path}/issues", params)]

    def create_issue(self, title: str, body: str, labels: Iterable[str]) -> RemoteIssue:
        """`POST /repos/{repo}/issues` with `feature:*` labels only (not idempotent)."""
        payload = {"title": title, "body": body, "labels": check_feature_labels(labels)}
        return parse_issue(self._call("POST", f"{self.repo_path}/issues", payload, idempotent=False).data)

    def update_issue(self, number: int, *, body: str | None = None, state: str | None = None,
                     state_reason: str | None = None) -> RemoteIssue:
        """`PATCH` the body and/or state (absolute values, so idempotent)."""
        payload: dict[str, Any] = {}
        if body is not None:
            payload["body"] = body
        if state is not None:
            if state not in ("open", "closed"):
                raise ValueError(f"invalid issue state {state!r}")
            payload["state"] = state
            if state_reason:
                payload["state_reason"] = state_reason
        return parse_issue(self._call("PATCH", f"{self.repo_path}/issues/{int(number)}", payload,
                                      idempotent=True).data)

    def add_labels(self, number: int, labels: Iterable[str]) -> tuple[str, ...]:
        """`POST .../labels` (adding a present label is a no-op)."""
        payload = {"labels": check_feature_labels(labels)}
        data = self._call("POST", f"{self.repo_path}/issues/{int(number)}/labels", payload, idempotent=True).data
        if not isinstance(data, list):
            raise GitHubResponseError("labels: expected a list")
        return tuple(str(item.get("name", "")) for item in data if isinstance(item, dict))

    def remove_label(self, number: int, label: str) -> None:
        """`DELETE .../labels/{name}`; an absent label (404) counts as removed."""
        check_feature_labels([label])
        self._call("DELETE", f"{self.repo_path}/issues/{int(number)}/labels/{quote(label, safe='')}",
                   idempotent=True, ok=(404,))

    def list_comments(self, number: int) -> list[RemoteComment]:
        """All comments, oldest first."""
        return [parse_comment(item) for item in self._pages(f"{self.repo_path}/issues/{int(number)}/comments", {})]

    def create_comment(self, number: int, body: str) -> RemoteComment:
        """`POST .../comments` (not idempotent: callers embed an operation marker)."""
        return parse_comment(self._call("POST", f"{self.repo_path}/issues/{int(number)}/comments", {"body": body},
                                        idempotent=False).data)

    # -- W4.5: planning labels, Issue events, Actions runs ---------------------------------

    def list_issue_events(self, number: int) -> list[RemoteIssueEvent]:
        """`GET .../issues/{number}/events`, every page, oldest first."""
        return [parse_issue_event(item) for item in self._pages(f"{self.repo_path}/issues/{int(number)}/events", {})]

    def add_worker_labels(self, number: int, labels: Iterable[str]) -> tuple[str, ...]:
        """`POST .../labels` with the four `worker:*` planning labels only."""
        payload = {"labels": check_worker_labels(labels)}
        data = self._call("POST", f"{self.repo_path}/issues/{int(number)}/labels", payload, idempotent=True).data
        if not isinstance(data, list):
            raise GitHubResponseError("labels: expected a list")
        return tuple(str(item.get("name", "")) for item in data if isinstance(item, dict))

    def remove_worker_label(self, number: int, label: str) -> None:
        """`DELETE .../labels/{name}` for one `worker:*` label; absent (404) counts as removed."""
        check_worker_labels([label])
        self._call("DELETE", f"{self.repo_path}/issues/{int(number)}/labels/{quote(label, safe='')}",
                   idempotent=True, ok=(404,))

    def ensure_worker_label(self, name: str, color: str, description: str) -> str:
        """Create a `worker:*` planning label if it is missing. Existing labels are never edited."""
        check_worker_labels([name])
        resp = self._call("GET", f"{self.repo_path}/labels/{quote(name, safe='')}", idempotent=True, ok=(404,))
        if resp.status != 404:
            return "exists"
        resp = self._call("POST", f"{self.repo_path}/labels", {"name": name, "color": color,
                                                               "description": description},
                          idempotent=True, ok=(422,))
        return "exists" if resp.status == 422 else "created"

    def get_workflow_run(self, run_id: int) -> dict[str, Any]:
        """`GET .../actions/runs/{id}` (validated fields only)."""
        return parse_workflow_run(self._call("GET", f"{self.repo_path}/actions/runs/{int(run_id)}",
                                             idempotent=True).data)

    # -- labels --------------------------------------------------------------------

    def ensure_label(self, name: str, color: str, description: str) -> str:
        """Create a `feature:*` label if it is missing. Existing labels are never edited."""
        check_feature_labels([name])
        resp = self._call("GET", f"{self.repo_path}/labels/{quote(name, safe='')}", idempotent=True, ok=(404,))
        if resp.status != 404:
            return "exists"
        resp = self._call("POST", f"{self.repo_path}/labels", {"name": name, "color": color,
                                                               "description": description},
                          idempotent=True, ok=(422,))
        return "exists" if resp.status == 422 else "created"

    def list_labels(self) -> list[dict[str, str]]:
        """Every repository label (name, color, description)."""
        return [{"name": str(item.get("name", "")), "color": str(item.get("color", "")),
                 "description": str(item.get("description") or "")}
                for item in self._pages(f"{self.repo_path}/labels", {}) if isinstance(item, dict)]

    # -- pull requests (W4.3.3; see the module docstring) -----------------------------------

    def authorize_pull_request(self, head: str, base: str) -> None:
        """Allow exactly ONE Draft PR from *head* into *base* (the publisher, after its checks). Refused while
        `github.publish.enabled` is false, for a head outside `feature/…` and for a base that is a feature branch."""
        if not self.settings.publish.enabled:
            raise PullRequestPolicyError(f"creating a pull request for {head!r} is disabled: github.publish.enabled "
                                         "is false; the feature keeps its single local PR candidate")
        if not _PR_HEAD_RE.fullmatch(head) or not _REF_RE.fullmatch(base) or base.startswith("feature/"):
            raise PullRequestPolicyError(f"a pull request may only go from a feature branch into a base branch, not "
                                         f"{head!r} → {base!r}")
        self._authorized.add((head, base))

    def create_pull_request(self, head: str, base: str, title: str, body: str, *,  # pylint: disable=too-many-arguments
                            draft: bool = True) -> PullRequest:
        """`POST /repos/{repo}/pulls`: ONE Draft PR, only as authorized (not idempotent: callers list first)."""
        if not self.settings.publish.enabled or (head, base) not in self._authorized:
            raise PullRequestPolicyError(f"creating a pull request for {head!r} is not authorized (github.publish."
                                         f"enabled={self.settings.publish.enabled}); only the publisher of an approved "
                                         "GitHub Issue's feature may open one")
        if not draft:
            raise PullRequestPolicyError("the coordinator opens Draft pull requests only")
        self._authorized.discard((head, base))
        payload = {"title": title[:256], "body": body, "head": head, "base": base, "draft": True,
                   "maintainer_can_modify": False}
        with self._creating():
            return parse_pull(self._call("POST", f"{self.repo_path}/pulls", payload, idempotent=False).data)

    @contextlib.contextmanager
    def _creating(self) -> Iterator[None]:
        self._pr_creation = True
        try:
            yield
        finally:
            self._pr_creation = False

    # -- W4.7 M5: the integration job's two writes (see the module docstring) -------------------------------------

    def _bind_integration(self, anchors: "IntegrationAnchors") -> None:
        """Bind the TRUST ANCHORS of this client's integration writes, ONCE (integration_authority.IntegrationAnchors:
        the state directory, the checkout, the project configuration file). PRIVATE, not part of the client's API: the
        `integration merge` command binds them while it builds its client, before the workflow gets it; they are never
        replaced. A caller of the client's public API has no way to bind, replace or supply them."""
        from .integration_authority import IntegrationAnchors as Anchors  # pylint: disable=import-outside-toplevel
        if type(anchors) is not Anchors:  # pylint: disable=unidiomatic-typecheck  # data, not a pluggable behaviour
            raise IntegrationWriteRefused(["the integration anchors must be an IntegrationAnchors"])
        if self._integration_anchors is not None:
            raise IntegrationWriteRefused(["the integration anchors of this client are bound once and never replaced"])
        self._integration_anchors = anchors

    @property
    def integration_bound(self) -> bool:
        """True once the trust anchors of the integration writes are bound (read-only)."""
        return self._integration_anchors is not None

    def _authorize_integration(self, operation: str, job_id: str, attempt: str, request: Mapping[str, Any],  # pylint: disable=too-many-arguments
                               repository: str, route: tuple[str, str]) -> None:
        """The write boundary: raises IntegrationWriteRefused (nothing sent) unless the persisted job authorizes exactly
        this operation, to exactly *route*, now. The caller supplies only WHAT it is about to send and where; whether
        that is authorized is decided by the concrete authority this client builds from its own anchors
        (integration_authority.py), never by anything the caller says or supplies."""
        if not self.settings.integration.enabled:
            raise IntegrationWriteRefused(["integration GitHub writes are disabled: github.integration.enabled is "
                                           "false"])
        anchors = self._integration_anchors
        if anchors is None:
            raise IntegrationWriteRefused(["the integration write is not authorized: this GitHub client has no "
                                           "integration anchors (only `integration merge --project-config FILE` "
                                           "builds a client that may send an integration write)"])
        from .integration_authority import IntegrationWriteAuthority  # pylint: disable=import-outside-toplevel
        IntegrationWriteAuthority(anchors, self).authorize(operation, job_id=job_id, attempt=attempt,
                                                           repository=repository, request=dict(request), route=route)

    @contextlib.contextmanager
    def _sending(self, route: tuple[str, str]) -> Iterator[None]:
        """The request core may send ONE request, to exactly *route* (the authorized one), inside this block."""
        self._integration_write = route
        try:
            yield
        finally:
            self._integration_write = None

    def create_integration_pull_request(self, head: str, base: str, title: str, body: str, *, job_id: str,
                                        attempt: str) -> PullRequest:
        """`POST /repos/{repo}/pulls`: ONE non-draft PR of an integration job, only when the write boundary finds the
        persisted `create-pr` *attempt* of *job_id* authorized (not idempotent: the caller looks up first and, after an
        ambiguous failure, looks up again — never a blind repeat). The route is integration_route's, from the
        configured repository — `repo_path` plays no part — and is the one the boundary authorized."""
        _plain(str, head=head, base=base, title=title, body=body, job_id=job_id, attempt=attempt)
        repository = self.settings.repository
        from .integration_authority import integration_route  # pylint: disable=import-outside-toplevel
        route = integration_route("create-pr", repository)
        self._authorize_integration("create-pr", job_id, attempt, {"head": head, "base": base, "draft": False},
                                    repository, route)
        payload = {"title": title[:256], "body": body, "head": head, "base": base, "draft": False,
                   "maintainer_can_modify": False}
        with self._sending(route):
            return parse_pull(self._call(route[0], route[1], payload, idempotent=False, retry=False).data)

    def merge_integration_pull_request(self, number: int, sha: str, *, job_id: str, attempt: str) -> MergeResponse:
        """`PUT /repos/{repo}/pulls/{number}/merge` with `merge_method=merge` and `sha` = the approved head SHA (GitHub
        refuses the call, HTTP 409, when the PR head is no longer that SHA), only when the write boundary finds the
        persisted `merge` *attempt* of *job_id* authorized. Not idempotent: an ambiguous failure raises
        GitHubUncertainWriteError — the caller reads the PR before anything else. The route is integration_route's,
        from the configured repository and *number* — `repo_path` plays no part — and is the one the boundary
        authorized (the recorded intent's PR, bound to the approved head and base)."""
        _plain(int, number=number)
        _plain(str, sha=sha, job_id=job_id, attempt=attempt)
        repository = self.settings.repository
        from .integration_authority import integration_route  # pylint: disable=import-outside-toplevel
        route = integration_route("merge", repository, number)
        self._authorize_integration("merge", job_id, attempt, {"number": number, "merge_method": "merge", "sha": sha},
                                    repository, route)
        return self._send_merge(route, number, sha)

    def _send_merge(self, route: tuple[str, str], number: int, sha: str) -> MergeResponse:
        """The ONE merge request to *route*, already authorized by the caller: a merge commit of exactly *sha*."""
        with self._sending(route):
            data = self._call(route[0], route[1], {"merge_method": "merge", "sha": sha}, idempotent=False,
                              retry=False).data
        if not isinstance(data, dict) or data.get("merged") is not True or not isinstance(data.get("sha"), str) \
                or not _SHA_RE.fullmatch(data["sha"]):
            raise GitHubResponseError(f"PUT pulls/{int(number)}/merge: the answer does not confirm a merge commit "
                                      "(the caller reads the PR to reconcile)")
        return MergeResponse(merged=True, sha=data["sha"], message=sanitize(data.get("message", ""), 200))

    # -- W4.6.3: the automatic merge of the publisher's own PR (automerge.py; see the module docstring) -----------

    def _feature_merging(self) -> None:
        if not self.settings.merge.enabled:
            raise PullRequestPolicyError("the automatic merge is disabled: github.merge.enabled is false")

    def mark_feature_pull_request_ready(self, number: int, node_id: str) -> None:
        """Mark the Draft PR *number* (GraphQL ID *node_id*) ready for review: GitHub merges no draft. Not idempotent:
        after an ambiguous failure the caller reads the PR first."""
        self._feature_merging()
        self._marking_ready = True
        try:
            data = self.graphql(MARK_READY, {"id": node_id}, mutation=True, idempotent=False)
        finally:
            self._marking_ready = False
        pull = (data.get("markPullRequestReadyForReview") or {}).get("pullRequest") or {}
        if pull.get("number") != number or pull.get("isDraft") is not False:
            raise GitHubResponseError(f"PR #{int(number)}: GitHub's answer does not confirm that it is ready")

    def authorize_feature_merge(self, number: int, sha: str) -> None:
        """Allow exactly ONE merge of PR *number* at head *sha* (automerge.py, after its checks)."""
        self._feature_merging()
        _plain(int, number=number)
        _plain(str, sha=sha)
        if number <= 0 or not _SHA_RE.fullmatch(sha):
            raise PullRequestPolicyError("a merge is authorized for one PR number and one full head commit SHA")
        self._feature_merge = (number, sha)

    def merge_feature_pull_request(self, number: int, sha: str, *, permitted: Callable[[], str]) -> MergeResponse:
        """`PUT /repos/{repo}/pulls/{number}/merge` with `merge_method=merge` and `sha`: once, only as authorized, and
        only when *permitted* () returns no objection and the PR, read after it as the last thing before the request,
        is open, no draft, at *sha* and into `dev`. A refusal sends nothing. Not idempotent."""
        granted, self._feature_merge = self._feature_merge, None
        self._feature_merging()
        if granted is None or granted != (number, sha):
            raise PullRequestPolicyError(f"the merge of PR #{number} at {sanitize(sha, 40)} is not authorized")
        from .integration_authority import integration_route  # pylint: disable=import-outside-toplevel
        route = integration_route("merge", self.settings.repository, number)
        problem = permitted()
        if problem:
            raise PullRequestPolicyError(f"PR #{number} is not merged: {problem}")
        pr = self.get_pull_request(number)
        problem = next((why for bad, why in (
            (pr.number != number, f"GitHub answered with PR #{pr.number}"),
            (pr.base != AUTOMATIC_MERGE_BASE, f"it targets {pr.base!r}, not {AUTOMATIC_MERGE_BASE!r}"),
            (pr.base_repo.lower() != self.settings.repository.lower(), "it targets another repository"),
            (pr.head_sha != sha, f"its head is {pr.head_sha[:12]}, not {sha[:12]}"),
            (pr.state != "open" or pr.merged, f"it is {'merged' if pr.merged else pr.state}"),
            (pr.draft, "it is a draft")) if bad), "")
        if problem:
            raise PullRequestPolicyError(f"PR #{number} is not merged: {problem}")
        return self._send_merge(route, number, sha)

    def list_pull_request_reviews(self, number: int) -> list[str]:
        """Who reviewed the PR on GitHub (`GET /pulls/{number}/reviews`: every review and inline comment), oldest
        first."""
        return [_login(item.get("user") if isinstance(item, dict) else None, "review")
                for item in self._pages(f"{self.repo_path}/pulls/{int(number)}/reviews", {})]

    def get_pull_request(self, number: int) -> PullRequest:
        """`GET /repos/{repo}/pulls/{number}` (with `merged` and `merged_by`)."""
        return parse_pull(self._call("GET", f"{self.repo_path}/pulls/{int(number)}", idempotent=True).data)

    def list_pull_requests(self, head: str | None = None, state: str = "all") -> list[PullRequest]:
        """PRs (read-only), optionally only those from branch *head* of this repository."""
        params = {"state": state}
        if head:
            params["head"] = f"{self.settings.owner}:{head}"
        return [parse_pull(item) for item in self._pages(f"{self.repo_path}/pulls", params)]
