"""Issue #104 (B1): the verified subscription scope shared availability is keyed by — whose Claude Code subscription a
run uses, never which model.

Identity. Before a model request every Claude Code path asks the CLI itself, with exactly the run's environment
(native_backend.check_subscription: `claude auth status --json`). The operator verified that answer's schema on the
production CLI (redacted, 2026-12-06): loggedIn, authMethod, apiProvider, analyticsDisabled, projectsDirectory,
configDirectory, loginExpiresAt, consoleProfileSignInOffered, email, orgId, orgName, subscriptionType,
storedClaudeAiLogin, planTier, storedLoginOrganizationUuid. A run has a scope only when ALL of these hold:

  * loggedIn true, authMethod `claude.ai`, apiProvider `firstParty` — the subscription (anything else is refused by
    the preflight anyway, and never scoped);
  * `email`, the only account-specific field, is one plain address; and `orgId`, the organization (the subscription
    context) the login acts for, is present. An organization alone is never an identity: members of one Team
    organization have their own usage limits;
  * `storedLoginOrganizationUuid`, when the CLI reports it, is bound too: another stored login organization is
    another context and is never equated with this one.

Left out on purpose: the model, orgName (a display name), subscriptionType and planTier (an upgraded plan is the same
account), configDirectory and projectsDirectory (where, not who), loginExpiresAt (it changes on every refresh) and
the remaining flags. Anything missing, empty or malformed: no scope, and the run keeps local recovery only.

Persistence. The identity never leaves memory: `account_identity` is a SHA-256 digest of the canonical fields, held
only by native_backend.SubscriptionCheck (outside its repr and comparison). What is persisted is the scope id: `cc1-`
and 24 hex digits of HMAC-SHA256 under a protected local key, `<state>/subscription/scope.key` — 32 random bytes, a
regular file of this user, mode 0600, in a directory of this user that nobody else can write, created once under the
coordinator lock (after the record that names it: `key_check`) and never replaced automatically; anything else about
it fails closed (SubscriptionKeyError: missing while durable state depends on it, unreadable, or another key). Only an
operator replaces a lost key (subscription_ledger.rebuild new_key). People see `claude-code #<8 hex digits>`
(`redacted`).

Trust model (operator decision, Issue #104 B3). Shared availability runs under the existing trust model of the
`native-cli` backend, native hardening on or off. Only coordinator processes write the record — but an agent that runs
code as the operator's OS user (e.g. an allowlisted `{python} -m pytest` executing tests the agent wrote) can modify any
coordinator state, this record and its key included. The key's mode 0600, the strict reader and the HMAC guard against
accidental damage, other users and an identity leaking from a copied record; they do NOT isolate the state from
processes of the same user. Native hardening or the `bwrap` backend would keep agent tools away from the state
directory: a possible future improvement, not a prerequisite (`activation_problem`). The planner and the reviewers run
Claude Code without tools.

Preliminary checks (operator decision D14). `IdentityCache` keeps an identity for IDENTITY_TTL_SECONDS for checks that
only decide whether to look further and spend nothing; the authoritative launch boundary always verifies afresh.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .errors import StateDirError

SCOPE_PREFIX = "cc1-"                  # Claude Code, identity scheme 1
SCOPE_ID = re.compile(r"^cc1-[0-9a-f]{24}$")
SUBSCRIPTION_DIR = "subscription"      # <state>/subscription/: the key and the availability record
KEY_FILE = "scope.key"
KEY_BYTES = 32
IDENTITY_TTL_SECONDS = 600.0           # D14: preliminary checks only
_REQUIRED = (("loggedIn", True), ("authMethod", "claude.ai"), ("apiProvider", "firstParty"))
_EMAIL = re.compile(r"^[^@\s]{1,128}@[^@\s]{1,253}$")
_TOKEN = re.compile(r"^[^\s\x00-\x1f\x7f]{1,200}$")   # an organization id: one printable word


def identity_problem(status: Any) -> str:
    """Why the CLI's `auth status` answer *status* establishes no subscription identity ('' : it does). Never
    quotes a value."""
    if not isinstance(status, Mapping):
        return "the authentication status is not an object"
    for key, wanted in _REQUIRED:
        if status.get(key) != wanted:
            return f"{key} is not {wanted!r} (not the claude.ai subscription)"
    email, org = status.get("email"), status.get("orgId")
    if not isinstance(email, str) or not _EMAIL.match(email.strip()):
        return "no single account email is reported (an organization alone is never an identity)"
    if not isinstance(org, str) or not _TOKEN.match(org.strip()):
        return "no organization id is reported (the subscription context is unknown)"
    stored = status.get("storedLoginOrganizationUuid")
    if stored is not None and (not isinstance(stored, str) or not _TOKEN.match(stored.strip())):
        return "storedLoginOrganizationUuid is malformed"
    return ""


def account_identity(status: Any) -> str | None:
    """The SHA-256 digest of the verified account and subscription context in *status* (None: not established; see
    the module docstring). Memory only: never persisted, printed or logged."""
    if identity_problem(status):
        return None
    stored = status.get("storedLoginOrganizationUuid")
    canonical = {"v": 1, "auth": "claude.ai", "api": "firstParty", "email": status["email"].strip().casefold(),
                 "org": status["orgId"].strip(), "stored_org": stored.strip() if isinstance(stored, str) else None}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# -- the protected local key --------------------------------------------------------------------------------------

def directory(root: Path) -> Path:
    """`<state>/subscription/`."""
    return Path(root) / SUBSCRIPTION_DIR


def ensure_directory(root: Path) -> Path:
    """`<state>/subscription/`, created mode 0700 when absent; refused unless a real directory of this user that no
    one else can write (StateDirError)."""
    path = directory(root)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise StateDirError(f"cannot create {path}: {exc}") from exc
    return checked_directory(path)


def checked_directory(path: Path) -> Path:
    """*path* if it is a directory of this user that group and others cannot write (never a link)."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise StateDirError(f"cannot inspect {path}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise StateDirError(f"{path} must be a directory of this user that group and others cannot write "
                            "(shared subscription state)")
    return path


def _read_key(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise StateDirError(f"cannot open the subscription scope key {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 \
                or info.st_size != KEY_BYTES:
            raise StateDirError(f"the subscription scope key {path} must be a {KEY_BYTES}-byte regular file of this "
                                "user with mode 0600")
        key = os.read(fd, KEY_BYTES + 1)
    finally:
        os.close(fd)
    if len(key) != KEY_BYTES:
        raise StateDirError(f"the subscription scope key {path} is truncated")
    return key


class SubscriptionKeyError(StateDirError):
    """The scope key the shared record depends on is missing, unreadable or another key (fail closed). Recovery is an
    operator decision: restore the matching key from a backup, or `worker subscription rebuild --new-key`. A key is
    never regenerated automatically once the record holds a scope."""


def key_check(key: bytes) -> str:
    """A fingerprint of *key*: the record keeps it to name the key its scope ids use (it reveals neither key nor
    identity)."""
    return "kc1-" + hmac.new(key, b"cc1 scope key check", hashlib.sha256).hexdigest()[:24]


def key_path(root: Path) -> Path:
    """`<state>/subscription/scope.key`."""
    return directory(root) / KEY_FILE


def write_key(root: Path, key: bytes) -> None:
    """Create the key file exclusively (O_EXCL: an existing key is never replaced), durably."""
    path = key_path(root)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, key)
        os.fsync(fd)
    finally:
        os.close(fd)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def checked_key(root: Path, check: str, dependency: Callable[[], str]) -> bytes | None:
    """The scope key, checked against *check* (the record's key_check; '' : none recorded). None when there is none and
    *dependency* (called only then) names nothing that depends on it. SubscriptionKeyError when it is missing although
    something depends on it, unreadable, or another key than *check* names."""
    path = key_path(root)
    if not os.path.lexists(path):
        depends = dependency()
        if depends:
            raise SubscriptionKeyError(f"the subscription scope key {path} is missing, but {depends}: restore it from "
                                       "a backup (it is never regenerated automatically)")
        return None
    try:
        checked_directory(path.parent)
        key = _read_key(path)
    except StateDirError as exc:
        raise SubscriptionKeyError(f"the subscription scope key is unreadable: {exc}") from exc
    if check and key_check(key) != check:
        raise SubscriptionKeyError(f"the subscription scope key {path} is not the key the shared record was written "
                                   "under: restore the matching key from a backup")
    return key


def scope_id(key: bytes, identity: str) -> str:
    """The persisted scope of *identity* under *key*."""
    return SCOPE_PREFIX + hmac.new(key, identity.encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def valid_scope(value: Any) -> bool:
    """A well-formed scope id."""
    return isinstance(value, str) and bool(SCOPE_ID.match(value))


def redacted(scope: str) -> str:
    """A scope for people: `claude-code #<8 hex digits>`."""
    return f"claude-code #{scope[len(SCOPE_PREFIX):len(SCOPE_PREFIX) + 8]}" if valid_scope(scope) else "claude-code #?"


# -- activation -----------------------------------------------------------------------------------------------------

def activation_problem(config: Any) -> str:
    """Why shared availability is not active under *config* ('' : it is): an explicit opt-in
    (`worker.retry.subscription.shared`, off by default) on top of the Worker's subscription retry policy. It does not
    depend on the execution backend or on native hardening (see the module docstring: the trust model)."""
    worker = config.worker
    if not worker.subscription_shared:
        return "worker.retry.subscription.shared is false"
    if not (worker.retry_enabled and worker.subscription_enabled):
        return "it needs worker.retry.enabled and worker.retry.subscription.enabled"
    return ""


# -- preliminary checks (D14) ---------------------------------------------------------------------------------------

class IdentityCache:
    """Identities for PRELIMINARY checks only (they decide whether to look further and spend nothing), kept for
    *ttl* seconds per caller key; an authoritative launch boundary verifies afresh and may `put` its result."""

    def __init__(self, ttl: float = IDENTITY_TTL_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl, self.clock = ttl, clock
        self._entries: dict[str, tuple[float, str | None]] = {}

    def get(self, key: str, probe: Callable[[], str | None]) -> str | None:
        """The identity for *key*: cached within the TTL, else *probe*d (and cached, None included)."""
        now = self.clock()
        hit = self._entries.get(key)
        if hit is not None and now - hit[0] < self.ttl:
            return hit[1]
        value = probe()
        self._entries[key] = (now, value)
        return value

    def put(self, key: str, identity: str | None) -> None:
        """A fresh authoritative check's result."""
        self._entries[key] = (self.clock(), identity)

    def forget(self) -> None:
        """Drop every entry."""
        self._entries.clear()
