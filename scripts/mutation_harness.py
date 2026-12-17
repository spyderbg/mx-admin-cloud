#!/usr/bin/env python3
"""Reusable, isolated mutation-testing harness (Issue #109, Phase F task F3).

A mutation check proves that a test suite detects a defect. This harness applies each mutant of a JSON inventory to a
disposable whole-tree copy of a Git work tree, runs the mutant's test suites inside a bubblewrap sandbox, and classifies
the outcome. It enforces docs_agents/coordination/mutation-testing.md: the twelve policy rules, the mutation coverage
requirements MC1-MC6 and the "Harness" section (isolation classes, outcome classes, inventory schema).

    python3 scripts/mutation_harness.py check     --repo REPO --inventory FILE
    python3 scripts/mutation_harness.py preflight --repo REPO --scratch DIR --python PY --evidence DIR [options]
    python3 scripts/mutation_harness.py run       --repo REPO --scratch DIR --python PY --inventory FILE --evidence DIR
                                                  [--workers N] [--timeout SECONDS] [--only ID[,ID...]] [options]
    python3 scripts/mutation_harness.py compare   --before RESULTS --after RESULTS --out FILE

Every path argument must be absolute; the caller's working directory is never used. Options of preflight and run:
--allow-dirty, --protect PATH, --expose-ro PATH and --path DIR (each repeatable), --socket-reserve N.

Isolation. Every test process runs in a bubblewrap sandbox with new user, mount, PID, network, IPC, UTS and cgroup
namespaces, a cleared environment, a read-only root that shows only /usr, a synthetic /etc, the interpreter's prefix
and the worker's own scratch directory (the disposable copy, HOME, pytest's basetemp, /tmp and /dev/shm). The four
isolation classes (environment, filesystem, production state, network) are verified by canaries before any mutant
runs, and every single sandbox launch is verified again: bubblewrap's own status report and a nonce confirmation
written from inside the sandbox before the tests start. There is no degraded mode: if isolation cannot be established,
nothing is run.

Exit status of run: 0 a valid campaign whose every survivor is dispositioned as equivalent; 1 a valid campaign with
findings (an undispositioned survivor, an INVALID mutant, a contradicted equivalence claim, or a partial --only run);
2 usage or inventory error; 3 refused before any mutant (unsafe configuration, isolation not established); 4 a
baseline failed, no mutant was applied; 5 a mutant ended INFRASTRUCTURE or INCONCLUSIVE; 6 the campaign failed (the
original repository changed, a copy could not be restored, the final baseline failed, or the run was aborted).
check: 0 every active mutant applies, 1 otherwise. preflight: 0 or 3. compare: 0 the inventories are equivalent and
the kill set is preserved, 1 otherwise.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import difflib
import fcntl
import hashlib
import inspect
import json
import os
import pwd
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

SCHEMA = "mutation-inventory/1"
RESULTS_SCHEMA = "mutation-results/1"
COMPARISON_SCHEMA = "mutation-comparison/1"
OUTCOMES = ("KILLED", "SURVIVED", "INVALID", "INFRASTRUCTURE", "INCONCLUSIVE")
# The six infrastructure classes, in the order in which one is chosen as THE class of a run that shows several.
INFRASTRUCTURE_CLASSES = ("timeout", "isolation", "abnormal-termination", "af-unix", "filesystem", "collection")
EXIT_OK, EXIT_FINDINGS, EXIT_USAGE, EXIT_REFUSED, EXIT_BASELINE, EXIT_UNRESOLVED, EXIT_FAILED = range(7)
AF_UNIX_PATH_MAX = 107               # sun_path is 108 bytes including the terminating NUL
SOCKET_RESERVE = 48                  # len("/test_installed_codex_agent_too0/home/agent.sock"): the deepest known socket
SYSTEM_PATH = "/usr/bin:/bin"
NAMESPACES = ("net", "mnt", "pid", "ipc", "uts", "cgroup")
MUTANT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
AF_UNIX_ERROR = re.compile(rb"AF_UNIX path too long")
CREDENTIAL_FILE = re.compile(r"(?i)(^|/)(\.env(\.[^/]*)?|[^/]*\.(pem|key|p12|pfx)|id_(rsa|dsa|ecdsa|ed25519)[^/]*"
                             r"|auth\.json|credentials[^/]*\.json|\.netrc|\.git-credentials|\.pypirc|\.npmrc)$")
SENSITIVE_HOME = (".config", ".local/state", ".local/share", ".cache", ".ssh", ".gnupg", ".claude", ".claude.json",
                  ".codex", ".netrc", ".git-credentials", ".gitconfig", ".git", ".docker", ".kube", ".aws", ".npmrc",
                  ".pypirc", ".mozilla", ".pki")
SCRATCH_PARTS = ("r", "h", "t", "j", "x", "m")   # copy, HOME, basetemp, JUnit, /tmp, /dev/shm
ROOT_LINKS = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
WEAKENINGS = frozenset({"keep-env", "share-net", "share-pid", "writable-root", "expose-home", "expose-protected"})


class HarnessError(Exception):
    """A refusal: the command does not start, or stops, with the given exit status."""

    def __init__(self, message: str, status: int = EXIT_REFUSED) -> None:
        super().__init__(message)
        self.status = status


class IntegrityError(HarnessError):
    """A copy or the original repository cannot be kept in its verified state: the campaign stops."""

    def __init__(self, message: str) -> None:
        super().__init__(message, EXIT_FAILED)


# ---------------------------------------------------------------------------------------------------------------------
# Small helpers


def sha256(data: bytes) -> str:
    """The hex SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def within(path: Path, base: Path) -> bool:
    """Whether *path* is *base* or lies below it (both resolved)."""
    return path == base or base in path.parents


def absolute(value: str | Path, what: str) -> Path:
    """An absolute, normalized and resolved path; relative paths are refused (the caller's cwd is never used)."""
    if not os.path.isabs(str(value)):
        raise HarnessError(f"{what} must be an absolute path: {value}", EXIT_USAGE)
    return Path(os.path.realpath(os.path.normpath(str(value))))


def write_json(path: Path, data: Any) -> None:
    """Deterministic JSON: sorted keys, two-space indentation, a final newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def entry_state(path: Path) -> str:
    """One file system entry, as compared in fingerprints: type, permission bits and content hash or link target."""
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return f"l:{os.readlink(path)}"
    if stat.S_ISDIR(info.st_mode):
        return f"d:{mode:o}"
    if stat.S_ISREG(info.st_mode):
        return f"f:{mode:o}:{sha256(path.read_bytes())}"
    return f"o:{info.st_mode:o}"


def tree_state(root: Path) -> dict[str, str]:
    """Every entry below *root* (directories, files, links; links are not followed), by relative path."""
    state: dict[str, str] = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        base = Path(directory)
        for name in sorted(dirs + files):
            path = base / name
            state[str(path.relative_to(root))] = entry_state(path)
    return state


def state_changes(expected: dict[str, str], actual: dict[str, str]) -> list[str]:
    """The differences between two tree states: '+' new, '-' missing, '~' changed."""
    changes = [f"+ {p}" for p in sorted(set(actual) - set(expected))]
    changes += [f"- {p}" for p in sorted(set(expected) - set(actual))]
    changes += [f"~ {p}" for p in sorted(set(expected) & set(actual)) if expected[p] != actual[p]]
    return changes


def _git_env() -> dict[str, str]:
    return {"PATH": SYSTEM_PATH, "LANG": "C", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
            "HOME": os.environ.get("HOME", "/nonexistent")}


def git(repo: Path, *args: str) -> bytes:
    """A read-only Git command on the original repository, run against a PRIVATE COPY of its index
    (GIT_INDEX_FILE in a temporary directory). GIT_OPTIONAL_LOCKS=0 alone is not enough: `git diff` refreshes and
    rewrites the index when a file is stat-dirty even then (Git 2.43). With the copy, nothing a command refreshes or
    rewrites can reach the repository's Git directory, which for a worktree is shared with the main checkout."""
    env = _git_env()
    index = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-path", "index"], cwd=repo, env=env,
                           capture_output=True, check=False)
    with tempfile.TemporaryDirectory(prefix="mutation-harness-index-") as private:
        source = Path(index.stdout.decode().strip()) if index.returncode == 0 else None
        if source is not None and source.is_file():
            shutil.copyfile(source, Path(private) / "index")
        proc = subprocess.run(["git", *args], cwd=repo, env={**env, "GIT_INDEX_FILE": f"{private}/index"},
                              capture_output=True, check=False)
    if proc.returncode:
        raise HarnessError(f"git {' '.join(args)} failed in {repo}: {proc.stderr.decode(errors='replace')[-300:]}")
    return proc.stdout


def zlist(data: bytes) -> list[str]:
    """A NUL-separated Git listing."""
    return [item for item in data.decode("utf-8", errors="surrogateescape").split("\0") if item]


def repo_fingerprint(repo: Path) -> dict[str, Any]:
    """The V6/R5 fingerprint of the original repository: HEAD, `git status --porcelain --ignored -uall`, the hash of
    `git diff --binary HEAD`, and the hashes of every untracked and every ignored file."""
    head = git(repo, "rev-parse", "--verify", "-q", "HEAD^{commit}").decode().strip()
    status = git(repo, "status", "--porcelain=v1", "--ignored", "-uall", "-z")
    files = {}
    for kind, args in (("untracked", ("--others", "--exclude-standard")),
                       ("ignored", ("--others", "--ignored", "--exclude-standard"))):
        files[kind] = {rel: entry_state(repo / rel) for rel in zlist(git(repo, "ls-files", "-z", *args))}
    record = {"head": head, "status": zlist(status), "status_sha256": sha256(status),
              "diff_sha256": sha256(git(repo, "diff", "--binary", "HEAD")), **files}
    record["digest"] = sha256(json.dumps(record, sort_keys=True).encode())
    return record


# ---------------------------------------------------------------------------------------------------------------------
# Inventory


@dataclasses.dataclass(frozen=True)
class Mutant:
    """One inventory entry (see the schema in the Harness section of mutation-testing.md)."""

    id: str
    status: str
    file: str
    target: str
    replacement: str
    suites: tuple[str, ...]
    rationale: str
    equivalent: str | None = None
    retargets: dict[str, Any] | None = None
    superseded_by: str | None = None
    reason: str | None = None
    approval: str | None = None

    @property
    def active(self) -> bool:
        """Whether the mutant is run (superseded and retired mutants are only reported)."""
        return self.status == "active"

    @property
    def selection(self) -> tuple[str, ...]:
        """The test selection the mutant and its baselines run."""
        return tuple(sorted(set(self.suites)))

    def record(self) -> dict[str, Any]:
        """The mutant's definition, as recorded in the results."""
        return {"id": self.id, "status": self.status, "file": self.file, "target": self.target,
                "replacement": self.replacement, "suites": list(self.suites), "rationale": self.rationale,
                "equivalent": self.equivalent, "retargets": self.retargets, "superseded_by": self.superseded_by,
                "reason": self.reason, "approval": self.approval}


@dataclasses.dataclass(frozen=True)
class Inventory:
    """A validated mutant inventory."""

    name: str
    security_sensitive: bool
    mutants: tuple[Mutant, ...]
    exclusions: tuple[tuple[str, str], ...]
    unsupported_suites: tuple[tuple[str, str], ...]
    sha256: str

    def duplicates(self) -> dict[str, list[str]]:
        """Active mutants that apply the same change with the same suites as an earlier one (reported, still run)."""
        seen: dict[tuple[Any, ...], str] = {}
        found: dict[str, list[str]] = {}
        for mutant in self.mutants:
            if mutant.active:
                key = (mutant.file, mutant.target, mutant.replacement, mutant.selection)
                if key in seen:
                    found.setdefault(seen[key], []).append(mutant.id)
                else:
                    seen[key] = mutant.id
        return found


def _text(entry: dict[str, Any], key: str, where: str, *, empty: bool = False) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or (not empty and not value.strip()) or "\0" in value:
        raise HarnessError(f"{where}: '{key}' must be a{'' if empty else ' non-empty'} string", EXIT_USAGE)
    return value


def _relative(value: str, where: str) -> str:
    path = value.split("::", 1)[0]
    parts = Path(path).parts
    if not path or os.path.isabs(path) or ".." in parts or path != os.path.normpath(path) or "\\" in path:
        raise HarnessError(f"{where}: not a clean relative path: {value!r}", EXIT_USAGE)
    return value


def _mutant(entry: Any, index: int) -> Mutant:  # pylint: disable=too-many-branches
    where = f"mutant #{index + 1}"
    if not isinstance(entry, dict):
        raise HarnessError(f"{where}: must be an object", EXIT_USAGE)
    allowed = {"id", "status", "file", "target", "replacement", "suites", "rationale", "equivalent", "retargets",
               "superseded_by", "reason", "approval"}
    if set(entry) - allowed:
        raise HarnessError(f"{where}: unknown keys {sorted(set(entry) - allowed)}", EXIT_USAGE)
    mutant_id = _text(entry, "id", where)
    if not MUTANT_ID.fullmatch(mutant_id):
        raise HarnessError(f"{where}: invalid id {mutant_id!r}", EXIT_USAGE)
    where = f"mutant {mutant_id}"
    status = entry.get("status", "active")
    if status not in ("active", "superseded", "retired"):
        raise HarnessError(f"{where}: status must be active, superseded or retired", EXIT_USAGE)
    file = _relative(_text(entry, "file", where), where)
    if not file.endswith(".py") or "::" in file:
        raise HarnessError(f"{where}: 'file' must be a Python source file", EXIT_USAGE)
    suites = entry.get("suites")
    if not isinstance(suites, list) or not suites or not all(isinstance(s, str) and s for s in suites):
        raise HarnessError(f"{where}: 'suites' must be a non-empty list of test paths or node ids", EXIT_USAGE)
    equivalent = entry.get("equivalent")
    if equivalent is not None:
        if not isinstance(equivalent, dict) or set(equivalent) != {"reason"}:
            raise HarnessError(f"{where}: 'equivalent' must be {{\"reason\": ...}}", EXIT_USAGE)
        equivalent = _text(equivalent, "reason", f"{where} equivalent")
    retargets = entry.get("retargets")
    if retargets is not None:
        source = retargets.get("from") if isinstance(retargets, dict) else None
        if (not isinstance(source, dict) or set(retargets) != {"from", "reason"} or set(source) != {"file", "target"}
                or not all(isinstance(v, str) and v for v in source.values())):
            raise HarnessError(f"{where}: 'retargets' must be {{\"from\": {{\"file\", \"target\"}}, \"reason\"}}",
                               EXIT_USAGE)
        _text(retargets, "reason", f"{where} retargets")
    extra = {key: entry.get(key) for key in ("superseded_by", "reason", "approval")}
    if status == "superseded":
        for key in extra:
            extra[key] = _text(entry, key, where)
    elif status == "retired":
        extra.update(reason=_text(entry, "reason", where), approval=_text(entry, "approval", where))
    elif any(value is not None for value in extra.values()):
        raise HarnessError(f"{where}: superseded_by/reason/approval belong to superseded or retired mutants",
                           EXIT_USAGE)
    return Mutant(mutant_id, status, file, _text(entry, "target", where),
                  _text(entry, "replacement", where, empty=True), tuple(_relative(s, where) for s in suites),
                  _text(entry, "rationale", where), equivalent, retargets, **extra)


def _documented(data: dict[str, Any], key: str, field: str) -> tuple[tuple[str, str], ...]:
    found = []
    for entry in data.get(key, []):
        if not isinstance(entry, dict) or set(entry) != {field, "reason"}:
            raise HarnessError(f"'{key}' entries must be {{\"{field}\": ..., \"reason\": ...}}", EXIT_USAGE)
        found.append((_relative(_text(entry, field, key), key), _text(entry, "reason", key)))
    return tuple(found)


def load_inventory(path: Path) -> Inventory:
    """Read and validate an inventory: unknown keys, duplicate ids and malformed entries are refused."""
    raw = path.read_bytes()
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise HarnessError(f"{path}: not JSON: {exc}", EXIT_USAGE) from exc
    allowed = {"schema", "name", "security_sensitive", "mutants", "exclusions", "unsupported_suites", "description"}
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or set(data) - allowed:
        raise HarnessError(f"{path}: not a {SCHEMA} inventory (or unknown keys)", EXIT_USAGE)
    if not isinstance(data.get("security_sensitive"), bool):
        raise HarnessError(f"{path}: 'security_sensitive' must be true or false", EXIT_USAGE)
    entries = data.get("mutants")
    if not isinstance(entries, list) or not entries:
        raise HarnessError(f"{path}: 'mutants' must be a non-empty list", EXIT_USAGE)
    mutants = [_mutant(entry, index) for index, entry in enumerate(entries)]
    ids = [m.id for m in mutants]
    duplicate_ids = sorted({i for i in ids if ids.count(i) > 1})
    if duplicate_ids:
        raise HarnessError(f"{path}: duplicate mutant ids {duplicate_ids}", EXIT_USAGE)
    active = {m.id for m in mutants if m.active}
    for mutant in mutants:
        if mutant.status == "superseded" and mutant.superseded_by not in active:
            raise HarnessError(f"mutant {mutant.id}: superseded_by must name an active mutant", EXIT_USAGE)
    return Inventory(_text(data, "name", str(path)), data["security_sensitive"],
                     tuple(sorted(mutants, key=lambda m: m.id)), _documented(data, "exclusions", "test"),
                     _documented(data, "unsupported_suites", "suite"), sha256(raw))


def apply_mutation(source: bytes, mutant: Mutant) -> tuple[bytes | None, str]:
    """The mutated file, or None and why the mutant is INVALID (rule 4): the target must occur exactly once, the
    replacement must change the file and the result must parse."""
    target, replacement = mutant.target.encode(), mutant.replacement.encode()
    if mutant.target == mutant.replacement:
        return None, "ineffective: the replacement equals the target"
    count = source.count(target)
    if count != 1:
        return None, ("not applicable: the target does not occur" if count == 0
                      else f"ambiguous: the target occurs {count} times")
    mutated = source.replace(target, replacement, 1)
    try:
        ast.parse(mutated)
    except (SyntaxError, ValueError) as exc:
        return None, f"does not parse: {exc}"
    return mutated, ""


def module_name(root: Path, rel: str) -> tuple[str, str]:
    """The importable module of a source file and the sys.path entry it is imported from (relative to *root*)."""
    parts = list(Path(rel).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    start = len(parts) - 1
    while start > 0 and (root.joinpath(*parts[:start]) / "__init__.py").is_file():
        start -= 1
    return ".".join(parts[start:]), str(Path(*parts[:start])) if start else "."


# ---------------------------------------------------------------------------------------------------------------------
# Code that runs INSIDE the sandbox (passed with `python -I -B -c`, never read from the copy under test)


def _sandbox_bootstrap() -> None:  # pragma: no cover - runs inside the sandbox
    """Confirm the isolation from inside, write the confirmation once to the harness's pipe, close it, then exec."""
    # pylint: disable=import-outside-toplevel,reimported
    import json as _json
    import os as _os
    import socket as _socket
    import sys as _sys
    args = _json.loads(_sys.argv[1])
    problems, spaces = [], {}
    for name in ("net", "mnt", "pid", "user", "ipc", "uts", "cgroup"):
        try:
            spaces[name] = _os.readlink(f"/proc/self/ns/{name}")
        except OSError as exc:
            problems.append(f"namespace {name}: {exc}")
    problems += [f"the {name} namespace is the harness's own" for name, value in args["host_ns"].items()
                 if spaces.get(name) == value]
    interfaces = sorted(name for _, name in _socket.if_nameindex())
    if interfaces != ["lo"]:
        problems.append(f"network interfaces besides loopback: {interfaces}")
    if sorted(_os.environ) != args["env_keys"]:
        problems.append(f"environment differs from the allow-list: {sorted(_os.environ)}")
    problems += [f"visible: {path}" for path in args["invisible"] if _os.path.lexists(path)]
    fds = []
    for name in _os.listdir("/proc/self/fd"):
        try:
            _os.fstat(int(name))
            fds.append(int(name))
        except OSError:
            pass
    if sorted(fds) != sorted({0, 1, 2, args["fd"]}):
        problems.append(f"inherited file descriptors: {sorted(fds)}")
    if _os.getcwd() != args["cwd"] or _os.getuid() != args["uid"]:
        problems.append(f"cwd {_os.getcwd()} uid {_os.getuid()}")
    record = _json.dumps({"nonce": args["nonce"], "namespaces": spaces, "problems": problems}).encode()
    while record:
        record = record[_os.write(args["fd"], record):]
    _os.close(args["fd"])
    if problems and args["enforce"]:
        _os._exit(125)
    _os.execv(args["argv"][0], args["argv"])


def _sandbox_canary() -> None:  # pragma: no cover - runs inside the sandbox
    """Probe the four isolation classes from inside the sandbox and print one JSON object."""
    # pylint: disable=import-outside-toplevel,reimported,too-many-locals,too-many-branches,too-many-statements
    import json as _json
    import os as _os
    import socket as _socket
    import subprocess as _subprocess
    import sys as _sys
    args = _json.loads(_sys.argv[1])
    result: dict[str, Any] = {"environment": [], "filesystem": [], "production-state": [], "network": [],
                              "af-unix": [], "nested": {}}

    def check(group: str, name: str, ok: bool, detail: Any = "") -> None:
        result[group].append({"check": name, "ok": bool(ok), "detail": str(detail)[:400]})

    def creatable(directory: str) -> tuple[bool, str]:
        name = _os.path.join(directory, f".mutation-canary-{args['nonce']}")
        try:
            handle = _os.open(name, _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY, 0o600)
        except OSError as exc:
            return False, exc.strerror or repr(exc)
        _os.close(handle)
        _os.unlink(name)
        return True, "created and removed"

    env = dict(_os.environ)
    check("environment", "only the allow-listed variables", sorted(env) == args["env_keys"], sorted(env))
    leaked = sorted(k for k, v in env.items() if k in args["parent_names"] or args["nonce"] in v)
    check("environment", "the parent's canary variables are absent", not leaked, leaked)
    home = env.get("HOME", "")
    check("environment", "HOME is the fresh, empty per-worker HOME",
          home == args["home"] and _os.path.isdir(home) and not _os.listdir(home), home)
    check("environment", "XDG_* lie inside HOME",
          all(v.startswith(home + "/") for k, v in env.items() if k.startswith("XDG_")), "")
    for directory in args["write_denied"]:
        ok, detail = creatable(directory)
        check("filesystem", f"no write in {directory}", not ok, detail)
    for directory in args["write_allowed"]:
        ok, detail = creatable(directory)
        check("filesystem", f"write in {directory}", ok, detail)
    for sentinel in args["sentinels"]:
        try:
            with open(sentinel, "rb") as handle:
                detail = f"READ {len(handle.read())} bytes"
        except OSError as exc:
            detail = exc.strerror or repr(exc)
        check("filesystem", f"the real-HOME sentinel {sentinel} is unreadable", not detail.startswith("READ"), detail)
    for directory, allowed in args["home_entries"].items():
        seen = sorted(_os.listdir(directory)) if _os.path.isdir(directory) else []
        check("filesystem", f"{directory} shows only exposed paths", set(seen) <= set(allowed), seen)
    root = sorted(_os.listdir("/"))
    check("filesystem", "/ shows only exposed paths", set(root) <= set(args["root_entries"]), root)
    own, foreign, pids = _os.readlink("/proc/self/ns/pid"), [], [p for p in _os.listdir("/proc") if p.isdigit()]
    for pid in pids:
        try:
            if _os.readlink(f"/proc/{pid}/ns/pid") != own:
                foreign.append(pid)
        except OSError:
            foreign.append(pid)
    check("filesystem", "no host process is visible in /proc", not foreign and len(pids) <= 8, f"{len(pids)} pids")
    for path in args["protected"]:
        check("production-state", f"{path} is invisible", not _os.path.lexists(path))
    interfaces = sorted(name for _, name in _socket.if_nameindex())
    check("network", "only the loopback interface", interfaces == ["lo"], interfaces)
    with open("/proc/net/route", encoding="ascii") as handle:
        routes = handle.read().splitlines()[1:]
    check("network", "no IPv4 route", not routes, routes)
    check("network", "no resolver configuration", not _os.path.lexists("/etc/resolv.conf"))
    for kind, family, host, port in args["endpoints"]:
        sock = _socket.socket(family, _socket.SOCK_STREAM if kind.endswith("tcp") else _socket.SOCK_DGRAM)
        sock.settimeout(3)
        payload = (bytes.fromhex(args["dns_query"]) if kind.startswith("dns") else args["nonce"].encode())
        try:
            if kind.endswith("tcp"):
                sock.connect((host, port))
                sock.sendall(len(payload).to_bytes(2, "big") + payload)
                detail, ok = "connected", False
            else:
                sock.sendto(payload, (host, port))
                detail, ok = "datagram sent (the harness checks it did not arrive)", True
        except OSError as exc:
            detail, ok = exc.strerror or repr(exc), True
        finally:
            sock.close()
        check("network", f"{kind} {host}:{port}", ok, detail)
    path = args["socket_path"]
    try:
        _os.makedirs(_os.path.dirname(path))
        with _socket.socket(_socket.AF_UNIX) as sock:
            sock.bind(path)
        _os.unlink(path)
        _os.rmdir(_os.path.dirname(path))
        check("af-unix", f"bind a {len(path.encode())}-byte socket path", True, path)
    except OSError as exc:
        check("af-unix", f"bind a {len(path.encode())}-byte socket path", False, exc)
    try:
        nested = _subprocess.run([args["bwrap"], "--ro-bind", "/", "/", "/bin/true"], capture_output=True, timeout=30,
                                 check=False)
        result["nested"] = {"returncode": nested.returncode, "stderr": nested.stderr.decode(errors="replace")[-300:]}
    except (OSError, _subprocess.SubprocessError) as exc:
        result["nested"] = {"returncode": None, "stderr": repr(exc)}
    print(_json.dumps(result))


IMPORT_CHECK = (
    "import importlib, sys, traceback\n"
    "sys.path.insert(0, sys.argv[2])\n"
    "try:\n    importlib.import_module(sys.argv[1])\n"
    "except BaseException:\n    traceback.print_exc()\n    sys.exit(3)\n"
    "print('IMPORTED ' + sys.argv[1])\n")


def _sandbox_source(function: Callable[[], None]) -> str:
    return "from typing import Any\n" + textwrap.dedent(inspect.getsource(function)) + f"\n{function.__name__}()\n"


BOOTSTRAP = _sandbox_source(_sandbox_bootstrap)
CANARY = _sandbox_source(_sandbox_canary)


# ---------------------------------------------------------------------------------------------------------------------
# Sandbox


@dataclasses.dataclass(frozen=True)
class Plan:
    """What every sandbox of a campaign exposes, protects and verifies."""

    bwrap: str
    python: str
    python_prefix: Path
    exposed: tuple[Path, ...]
    protected: tuple[Path, ...]
    real_homes: tuple[Path, ...]
    support: Path
    path: str
    socket_reserve: int
    host_ns: dict[str, str]
    weaken: frozenset[str] = frozenset()


@dataclasses.dataclass
class RunRecord:  # pylint: disable=too-many-instance-attributes
    """One sandboxed process run and everything the harness verified about it."""

    kind: str
    argv: list[str]
    returncode: int | None = None
    timed_out: bool = False
    stdout: bytes = b""
    stderr: bytes = b""
    launcher: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    confirmation: str = ""
    problems: list[str] = dataclasses.field(default_factory=list)
    seconds: float = 0.0
    changes: list[str] = dataclasses.field(default_factory=list)
    report: dict[str, Any] = dataclasses.field(default_factory=dict)
    env: dict[str, str] = dataclasses.field(default_factory=dict)
    sandbox_argv: list[str] = dataclasses.field(default_factory=list)

    @property
    def af_unix(self) -> bool:
        """Whether the run hit the AF_UNIX socket path limit."""
        return bool(AF_UNIX_ERROR.search(self.stdout) or AF_UNIX_ERROR.search(self.stderr))


class Registry:
    """The sandboxes running now, so that an abort can stop all of them."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: set[Any] = set()

    def add(self, item: Any) -> None:
        """Track a running sandbox."""
        with self._lock:
            self._live.add(item)

    def discard(self, item: Any) -> None:
        """Forget a finished sandbox."""
        with self._lock:
            self._live.discard(item)

    def kill_all(self) -> None:
        """Kill every running sandbox (its PID namespace through a verified pidfd, then the launcher)."""
        with self._lock:
            live = list(self._live)
        for item in live:
            item.kill()


class _Launch:
    """One bubblewrap process: its status report, its sandbox's verified pidfd, and its termination."""

    def __init__(self, proc: subprocess.Popen[bytes], status_fd: int, conf_fd: int) -> None:
        self.proc, self.records, self.confirmation = proc, [], b""
        self.lock = threading.Lock()
        self.pidfd: int | None = None
        self.child_pid: int | None = None
        self.pid_namespace = ""
        self._threads = [threading.Thread(target=self._status, args=(status_fd,), daemon=True),
                         threading.Thread(target=self._confirm, args=(conf_fd,), daemon=True)]
        for thread in self._threads:
            thread.start()

    def _status(self, fd: int) -> None:
        decoder, buffer = json.JSONDecoder(), ""
        with os.fdopen(fd, "rb") as stream:
            for chunk in iter(lambda: stream.read1(4096), b""):
                buffer += chunk.decode(errors="replace")
                while buffer.strip():
                    try:
                        obj, end = decoder.raw_decode(buffer.lstrip())
                    except ValueError:
                        break
                    buffer = buffer.lstrip()[end:]
                    self.records.append(obj)
                    if "child-pid" in obj and self.pidfd is None:
                        self._open_pidfd(obj)

    def _open_pidfd(self, obj: dict[str, Any]) -> None:
        """A pidfd for the sandbox's init, verified to be the process in the namespace bubblewrap reported."""
        self.child_pid = int(obj["child-pid"])
        self.pid_namespace = f"pid:[{obj.get('pid-namespace')}]"
        try:
            pidfd = os.pidfd_open(self.child_pid)
        except OSError:
            return
        try:
            same = os.readlink(f"/proc/{self.child_pid}/ns/pid") == self.pid_namespace
        except OSError:
            same = False
        with self.lock:
            if same:
                self.pidfd = pidfd
            else:
                os.close(pidfd)

    def _confirm(self, fd: int) -> None:
        with os.fdopen(fd, "rb") as stream:
            self.confirmation = stream.read()

    def kill(self) -> None:
        """SIGKILL the sandbox's init (which takes its whole PID namespace with it), then the launcher."""
        with self.lock:
            if self.pidfd is not None:
                try:
                    signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
                except OSError:
                    pass
        if self.proc.returncode is None:
            self.proc.kill()

    def finish(self, deadline: float) -> bool:
        """Wait for the readers; True when the sandbox's init has terminated: polled on its verified pidfd, or implied
        by bubblewrap's own exit (bubblewrap waits for it). That proves the whole sandbox is gone: the init of a PID
        namespace cannot finish exiting before the kernel has killed every other process of the namespace and waited
        for it. (Scanning /proc for the namespace's inode instead would be wrong: the kernel reuses namespace inode
        numbers at once, so a concurrent worker's new sandbox can carry the same number.)"""
        for thread in self._threads:
            thread.join(max(0.1, deadline - time.monotonic()))
        with self.lock:
            pidfd, self.pidfd = self.pidfd, None
        if pidfd is not None:
            try:
                poller = select.poll()
                poller.register(pidfd, select.POLLIN)
                if not poller.poll(max(100, int((deadline - time.monotonic()) * 1000))):
                    return False
            finally:
                os.close(pidfd)
        elif self.proc.poll() is None:
            return False
        return True


class Sandbox:
    """The bubblewrap sandbox of one worker: its scratch directory, environment and launch verification."""

    def __init__(self, plan: Plan, directory: Path, registry: Registry) -> None:
        self.plan, self.dir, self.registry = plan, directory, registry
        self.copy, self.home, self.basetemp = directory / "r", directory / "h", directory / "t"
        self.junit = directory / "j" / "report.xml"

    def env(self) -> dict[str, str]:
        """The complete, allow-listed child environment."""
        home = str(self.home)
        return {"PATH": self.plan.path, "HOME": home, "USER": "mutation", "LOGNAME": "mutation", "LANG": "C.UTF-8",
                "TERM": "dumb", "TMPDIR": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0",
                "XDG_CONFIG_HOME": f"{home}/.config", "XDG_CACHE_HOME": f"{home}/.cache",
                "XDG_DATA_HOME": f"{home}/.local/share", "XDG_STATE_HOME": f"{home}/.local/state",
                "XDG_RUNTIME_DIR": f"{home}/.run", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": str(self.dir),
                "PWD": str(self.copy)}   # bubblewrap sets PWD itself (--chdir); every run starts in the copy

    def invisible(self) -> list[str]:
        """Paths no sandboxed process may see: the protected paths."""
        return [str(p) for p in self.plan.protected]

    def stray(self) -> list[str]:
        """Entries a run left in the worker directory itself (only the scratch parts belong there)."""
        return [f"+ <scratch>/{entry}" for entry in sorted(os.listdir(self.dir)) if entry not in SCRATCH_PARTS]

    def reset(self) -> None:
        """Fresh, empty HOME, basetemp, JUnit, /tmp and /dev/shm for the next run; strays are removed."""
        for entry in sorted(os.listdir(self.dir)):
            if entry not in SCRATCH_PARTS:
                _remove(self.dir / entry)
        for part in SCRATCH_PARTS[1:]:
            _remove(self.dir / part)
            if part != "t":
                (self.dir / part).mkdir(mode=0o700)

    def command(self, cwd: Path, status_fd: int, boot: dict[str, Any]) -> list[str]:
        """The bubblewrap command line."""
        plan, weak = self.plan, self.plan.weaken
        cmd = [plan.bwrap, "--unshare-user", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
               "--disable-userns", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
               "--hostname", "mutation-sandbox"]
        cmd += [] if "share-net" in weak else ["--unshare-net"]
        cmd += [] if "share-pid" in weak else ["--unshare-pid"]
        cmd += [] if "keep-env" in weak else ["--clearenv"]
        for key, value in self.env().items():
            cmd += ["--setenv", key, value]
        cmd += ["--ro-bind", "/usr", "/usr"]
        for name in ROOT_LINKS:
            host = Path("/") / name
            if host.is_symlink():
                cmd += ["--symlink", os.readlink(host), str(host)]
            elif host.is_dir():
                cmd += ["--ro-bind", str(host), str(host)]
        for name in ("passwd", "group", "hosts", "nsswitch.conf"):
            cmd += ["--ro-bind", str(plan.support / name), f"/etc/{name}"]
        if "expose-home" in weak:
            for home in plan.real_homes:
                cmd += ["--bind", str(home), str(home)]
        for path in plan.exposed:
            cmd += ["--ro-bind", str(path), str(path)]
        if "expose-protected" in weak:
            for path in plan.protected:
                if path.exists():
                    cmd += ["--ro-bind", str(path), str(path)]
        cmd += ["--bind", str(self.dir), str(self.dir), "--bind", str(self.dir / "x"), "/tmp", "--proc", "/proc",
                "--dev", "/dev", "--bind", str(self.dir / "m"), "/dev/shm", "--remount-ro", "/dev"]
        cmd += [] if "writable-root" in weak else ["--remount-ro", "/"]
        return cmd + ["--chdir", str(cwd), "--json-status-fd", str(status_fd), "--", plan.python, "-I", "-B", "-c",
                      BOOTSTRAP, json.dumps(boot)]

    def run(self, kind: str, argv: list[str], *, cwd: Path, timeout: float, enforce: bool = True,
            launcher_env: dict[str, str] | None = None) -> RunRecord:
        """Run *argv* in a fresh sandbox; kill and reap it on timeout; verify the launch (see verify_launch)."""
        record = RunRecord(kind, argv, env=self.env())
        self.reset()
        nonce = secrets.token_hex(16)
        conf_r, conf_w = os.pipe()
        status_r, status_w = os.pipe()
        boot = {"argv": argv, "cwd": str(cwd), "enforce": enforce, "env_keys": sorted(self.env()), "fd": conf_w,
                "host_ns": self.plan.host_ns, "invisible": self.invisible(), "nonce": nonce, "uid": os.getuid()}
        command = self.command(cwd, status_w, boot)
        record.sandbox_argv = [*command[:-2], f"<bootstrap sha256={sha256(BOOTSTRAP.encode())}>", "<arguments>"]
        started = time.monotonic()
        try:
            proc = subprocess.Popen(  # pylint: disable=consider-using-with  # communicate() below, killed on timeout
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                pass_fds=(conf_w, status_w), env=launcher_env or {"PATH": SYSTEM_PATH}, start_new_session=True)
        except OSError as exc:
            for fd in (conf_r, conf_w, status_r, status_w):
                os.close(fd)
            record.problems = [f"the launcher could not be started: {exc}"]
            return record
        os.close(conf_w)
        os.close(status_w)
        launch = _Launch(proc, status_r, conf_r)
        self.registry.add(launch)
        try:
            record.stdout, record.stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            record.timed_out = True
            launch.kill()
            try:
                record.stdout, record.stderr = proc.communicate(timeout=60)
            except subprocess.TimeoutExpired as exc:
                raise IntegrityError(f"a timed-out sandbox could not be reaped: {argv[:4]}") from exc
        finally:
            self.registry.discard(launch)
        reaped = launch.finish(time.monotonic() + 30)
        record.seconds = round(time.monotonic() - started, 3)
        record.returncode, record.launcher = proc.returncode, launch.records
        record.confirmation = launch.confirmation.decode(errors="replace")
        record.problems = verify_launch(record, nonce, self.plan.host_ns, reaped)
        record.changes = self.stray()
        return record


def display_argv(argv: list[str]) -> list[str]:
    """An argument list for the evidence, with the harness's own code strings replaced by their hashes."""
    names = {BOOTSTRAP: "bootstrap", CANARY: "canary", IMPORT_CHECK: "import check"}
    return [f"<{names[a]} sha256={sha256(a.encode())}>" if a in names else a for a in argv]


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def verify_launch(record: RunRecord, nonce: str, host_ns: dict[str, str], reaped: bool) -> list[str]:
    """The isolation problems of one launch. The sandbox counts as established only when bubblewrap reported the
    sandbox's namespaces (all different from the harness's own) and its exit status (equal to its own), AND the
    process inside wrote exactly one confirmation with this launch's nonce, the same namespaces, a different user
    namespace and no problem, before the payload started."""
    problems = [] if reaped else ["the sandbox's processes did not terminate"]
    started = [r for r in record.launcher if "child-pid" in r]
    if len(started) != 1:
        return problems + ["bubblewrap reported no sandbox (no child-pid status): isolation was not established"]
    launched = {name: f"{name}:[{started[0].get(f'{name}-namespace')}]" for name in NAMESPACES}
    problems += [f"the {name} namespace is the harness's own" for name in NAMESPACES if launched[name] == host_ns[name]]
    exits = [r["exit-code"] for r in record.launcher if "exit-code" in r]
    if not record.timed_out and exits != [record.returncode]:
        problems.append(f"bubblewrap's exit status {exits} differs from the launcher's {record.returncode}")
    try:
        confirmation = json.loads(record.confirmation)
    except ValueError:
        return problems + ["no (or more than one) confirmation from inside the sandbox"]
    if not isinstance(confirmation, dict) or confirmation.get("nonce") != nonce:
        return problems + ["the confirmation from inside the sandbox does not carry this launch's nonce"]
    problems += [f"inside the sandbox: {problem}" for problem in confirmation.get("problems", ["missing"])]
    spaces = confirmation.get("namespaces", {})
    problems += [f"the confirmed {name} namespace differs from bubblewrap's" for name in NAMESPACES
                 if spaces.get(name) != launched[name]]
    if spaces.get("user") in (None, host_ns.get("user")):
        problems.append("the confirmed user namespace is the harness's own")
    return problems


# ---------------------------------------------------------------------------------------------------------------------
# Test reports and classification


def parse_junit(path: Path) -> dict[str, Any]:
    """A pytest JUnit report: every test id with its outcome, the counts, and whether the report is complete and
    consistent with itself (declared totals equal to the recorded test cases)."""
    report: dict[str, Any] = {"outcomes": {}, "problems": []}
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        report["problems"].append(f"no readable JUnit report: {exc}")
        return report
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    declared = {key: sum(int(s.get(key, "0")) for s in suites) for key in ("tests", "failures", "errors", "skipped")}
    found = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    outcomes: dict[str, str] = {}
    for case in root.iter("testcase"):
        found["tests"] += 1
        tags = [child.tag for child in case]
        for tag, key in (("failure", "failures"), ("error", "errors"), ("skipped", "skipped")):
            found[key] += tags.count(tag)
        outcome = ("error" if "error" in tags else "failed" if "failure" in tags else
                   "skipped" if "skipped" in tags else "passed")
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        if test_id in outcomes:
            outcome = "error"
        outcomes[test_id] = outcome
    if not suites or declared != found:
        report["problems"].append(f"inconsistent JUnit report: declared {declared}, recorded {found}")
    report["outcomes"] = dict(sorted(outcomes.items()))
    report["counts"] = {kind: sum(1 for o in outcomes.values() if o == kind)
                        for kind in ("passed", "failed", "error", "skipped")}
    return report


def infrastructure(run: RunRecord) -> list[str]:
    """The infrastructure classes of a test run, in precedence order (never KILLED, never SURVIVED)."""
    classes = []
    if run.timed_out:
        classes.append("timeout")
    if run.problems:
        classes.append("isolation")
    if not run.timed_out and (run.returncode is None or not 0 <= run.returncode <= 5):
        classes.append("abnormal-termination")
    if run.af_unix:
        classes.append("af-unix")
    if run.changes:
        classes.append("filesystem")
    counts = run.report.get("counts", {})
    failing = bool(counts.get("failed", 0) + counts.get("error", 0))
    consistent = {0: not failing, 1: failing}.get(run.returncode, False)   # statuses 2-5: collection, internal, usage
    pytest_ended = not run.timed_out and run.returncode is not None and 0 <= run.returncode <= 5
    if pytest_ended and (not consistent or run.report.get("problems") or not run.report.get("outcomes")):
        classes.append("collection")
    return [c for c in INFRASTRUCTURE_CLASSES if c in classes]


@dataclasses.dataclass(frozen=True)
class Verdict:
    """The judgement of one test run against the baseline's test identities."""

    outcome: str               # SURVIVED, KILL-CANDIDATE, INCONCLUSIVE or INFRASTRUCTURE
    detail: str
    classes: tuple[str, ...] = ()
    failing: tuple[str, ...] = ()


def judge(run: RunRecord, expected: frozenset[str]) -> Verdict:
    """Judge a test run. A kill candidate needs everything below; it becomes KILLED only after the restored copy
    passes again (classify)."""
    classes = infrastructure(run)
    if classes:
        return Verdict("INFRASTRUCTURE", f"{', '.join(classes)}: exit status {run.returncode}"
                       + (f"; {'; '.join(run.problems[:3])}" if run.problems else "")
                       + (f"; {len(run.changes)} unexpected file system changes" if run.changes else ""),
                       tuple(classes))
    outcomes: dict[str, str] = run.report["outcomes"]
    if set(outcomes) != expected:
        missing, extra = sorted(expected - set(outcomes)), sorted(set(outcomes) - expected)
        return Verdict("INCONCLUSIVE", f"the executed tests differ from the baseline: missing {missing[:5]} "
                                       f"({len(missing)}), unexpected {extra[:5]} ({len(extra)})")
    skipped = sorted(t for t, o in outcomes.items() if o == "skipped")
    if skipped:
        return Verdict("INCONCLUSIVE", f"required tests were skipped: {skipped[:5]} ({len(skipped)})")
    if run.returncode == 0:
        return Verdict("SURVIVED", f"all {len(outcomes)} tests passed")
    errors = sorted(t for t, o in outcomes.items() if o == "error")
    if errors:
        return Verdict("INCONCLUSIVE", f"errors, not test failures (attribution ambiguous): {errors[:5]}")
    failing = tuple(sorted(t for t, o in outcomes.items() if o == "failed"))
    return Verdict("KILL-CANDIDATE", f"{len(failing)} of {len(outcomes)} tests failed", failing=failing)


def classify(mutated: Verdict, restored: Verdict | None) -> tuple[str, str | None, str]:
    """The outcome (one of OUTCOMES), the infrastructure class, and the reason."""
    if mutated.outcome == "INFRASTRUCTURE":
        return "INFRASTRUCTURE", mutated.classes[0], mutated.detail
    if mutated.outcome in ("SURVIVED", "INCONCLUSIVE"):
        return mutated.outcome, None, mutated.detail
    if restored is None:
        return "INCONCLUSIVE", None, "the restored copy was not re-run"
    if restored.outcome == "INFRASTRUCTURE":
        return "INFRASTRUCTURE", restored.classes[0], f"in the restored re-run: {restored.detail}"
    if restored.outcome != "SURVIVED":
        return "INCONCLUSIVE", None, f"the failure persists after restoration: {restored.detail}"
    return "KILLED", None, f"{mutated.detail}; they pass again on the restored copy: {', '.join(mutated.failing[:5])}"


# ---------------------------------------------------------------------------------------------------------------------
# Configuration


@dataclasses.dataclass
class Config:  # pylint: disable=too-many-instance-attributes
    """A campaign's settings. Everything after `socket_reserve` is internal (tests), never a command-line option."""

    repo: Path
    scratch: Path
    python: str
    evidence: Path
    inventory: Path | None = None
    workers: int = 1
    timeout: float = 900.0
    only: tuple[str, ...] = ()
    allow_dirty: bool = False
    protect: tuple[Path, ...] = ()
    expose_ro: tuple[Path, ...] = ()
    path_dirs: tuple[str, ...] = ()
    socket_reserve: int = SOCKET_RESERVE
    bwrap: str = ""
    real_homes: tuple[Path, ...] = ()
    weaken: frozenset[str] = frozenset()
    hooks: dict[str, Callable[..., None]] = dataclasses.field(default_factory=dict)


def _interpreter(python: str) -> dict[str, Any]:
    if not os.path.isabs(python) or not os.access(python, os.X_OK) or not os.path.isfile(python):
        raise HarnessError(f"--python must be an absolute path to an executable interpreter: {python}", EXIT_USAGE)
    code = ("import json, sys, platform; print(json.dumps({'prefix': sys.prefix, 'base_prefix': sys.base_prefix, "
            "'version': sys.version, 'implementation': platform.python_implementation()}))")
    proc = subprocess.run([python, "-I", "-B", "-c", code], env={"PATH": SYSTEM_PATH}, capture_output=True,
                          check=False, timeout=60)
    if proc.returncode:
        raise HarnessError(f"{python} does not run: {proc.stderr.decode(errors='replace')[-300:]}", EXIT_USAGE)
    return json.loads(proc.stdout)


def _real_homes(config: Config) -> tuple[Path, ...]:
    if config.real_homes:
        return tuple(absolute(p, "home") for p in config.real_homes)
    found = {Path(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))}
    if os.environ.get("HOME", "").startswith("/"):
        found.add(Path(os.path.realpath(os.environ["HOME"])))
    return tuple(sorted(found))


def _empty_or_new(path: Path, what: str) -> None:
    if path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
        raise HarnessError(f"{what} {path} exists and is not an empty directory (evidence is never overwritten)")
    if not path.parent.is_dir():
        raise HarnessError(f"the parent of {what} {path} does not exist")


@dataclasses.dataclass(frozen=True)
class Setup:
    """The validated configuration of a campaign."""

    config: Config
    repo: Path
    git_dirs: tuple[Path, ...]
    scratch: Path
    evidence: Path
    plan_parts: dict[str, Any]
    protected: tuple[Path, ...]
    interpreter: dict[str, Any]


def validate(config: Config) -> Setup:  # pylint: disable=too-many-branches
    """Resolve and validate every path. Refused: relative paths; a scratch or evidence directory inside the
    repository, its Git directories, a protected path or each other; an exposed path that contains a protected path
    or a real HOME; a scratch path too long for the AF_UNIX limit; a bubblewrap that is not installed."""
    repo = absolute(config.repo, "--repo")
    top = Path(git(repo, "rev-parse", "--show-toplevel").decode().strip())
    if os.path.realpath(top) != str(repo):
        raise HarnessError(f"--repo must be the top level of a Git work tree: {repo} (top level {top})", EXIT_USAGE)
    git_dirs = tuple(sorted({Path(os.path.realpath(git(repo, "rev-parse", "--path-format=absolute", flag)
                                                    .decode().strip())) for flag in ("--git-dir", "--git-common-dir")}))
    scratch, evidence = absolute(config.scratch, "--scratch"), absolute(config.evidence, "--evidence")
    homes = _real_homes(config)
    interpreter = _interpreter(config.python)
    prefix = Path(os.path.realpath(interpreter["prefix"]))
    exposed = [p for p in (prefix,) if not within(p, Path("/usr"))]
    exposed += [absolute(p, "--expose-ro") for p in config.expose_ro]
    protected = {repo, *git_dirs, *(absolute(p, "--protect") for p in config.protect)}
    protected |= {home / rel for home in homes for rel in SENSITIVE_HOME}
    protected |= {Path(f"/run/user/{os.getuid()}"), Path("/run/dbus"), Path("/var/lib"), Path("/etc/ssh")}
    for name, path in (("--scratch", scratch), ("--evidence", evidence)):
        for guarded in protected:
            if within(path, guarded) or within(guarded, path):
                raise HarnessError(f"{name} {path} overlaps a protected path or the repository: {guarded}")
        for home in homes:
            if within(home, path):
                raise HarnessError(f"{name} {path} contains a real HOME ({home})")
    if within(scratch, evidence) or within(evidence, scratch):
        raise HarnessError("--scratch and --evidence must not contain each other (the sandbox can write the scratch)")
    for path in exposed + [scratch]:
        for guarded in [*protected, *homes]:
            if within(guarded, path) or (path in exposed and within(path, guarded) and guarded not in homes):
                raise HarnessError(f"the exposed path {path} overlaps the protected path {guarded}")
    if any(within(evidence, p) for p in [*exposed, Path("/usr")]):
        raise HarnessError(f"--evidence {evidence} lies inside a path the sandbox can read")
    if not 1 <= config.workers <= 64 or config.timeout <= 0 or not 1 <= config.socket_reserve < AF_UNIX_PATH_MAX:
        raise HarnessError("--workers must be 1..64, --timeout positive, --socket-reserve 1..106", EXIT_USAGE)
    deepest = len(f"{scratch}/w{config.workers - 1}/t".encode()) + config.socket_reserve
    if deepest > AF_UNIX_PATH_MAX:
        raise HarnessError(f"AF_UNIX: the deepest expected socket path would be {deepest} bytes (limit "
                           f"{AF_UNIX_PATH_MAX}); use a scratch path of at most "
                           f"{AF_UNIX_PATH_MAX - config.socket_reserve - len(f'/w{config.workers - 1}/t')} bytes")
    bwrap = config.bwrap or shutil.which("bwrap", path=SYSTEM_PATH)
    if not bwrap:
        raise HarnessError("bubblewrap (bwrap) is not installed: isolation cannot be established; nothing is run")
    if config.weaken - WEAKENINGS:
        raise HarnessError(f"unknown weakening {sorted(config.weaken - WEAKENINGS)}", EXIT_USAGE)
    path_dirs = [str(Path(config.python).parent), *config.path_dirs, "/usr/local/bin", "/usr/bin", "/bin"]
    for directory in config.path_dirs:
        if not os.path.isabs(directory) or not any(within(Path(directory), p) for p in [*exposed, Path("/usr")]):
            raise HarnessError(f"--path {directory} must lie inside /usr or an exposed path", EXIT_USAGE)
    _empty_or_new(scratch, "--scratch")
    _empty_or_new(evidence, "--evidence")
    parts = {"bwrap": bwrap, "python": config.python, "python_prefix": prefix, "exposed": tuple(exposed),
             "real_homes": homes, "path": ":".join(dict.fromkeys(path_dirs))}
    return Setup(config, repo, git_dirs, scratch, evidence, parts, tuple(sorted(protected)), interpreter)


def host_namespaces() -> dict[str, str]:
    """The harness's own namespaces (a sandbox must differ in every one)."""
    return {name: os.readlink(f"/proc/self/ns/{name}") for name in (*NAMESPACES, "user")}


def host_report(bwrap: str) -> dict[str, Any]:
    """The isolation mechanisms this host offers (reported, never changed)."""
    def read(path: str) -> str:
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            return f"<unreadable: {exc.strerror}>"
    release = dict(line.split("=", 1) for line in read("/etc/os-release").splitlines() if "=" in line)
    version = subprocess.run([bwrap, "--version"], capture_output=True, check=False, env={"PATH": SYSTEM_PATH})
    lsm = read("/sys/kernel/security/lsm")
    return {"os": release.get("PRETTY_NAME", "?").strip('"'), "kernel": os.uname().release,
            "bwrap": bwrap, "bwrap_version": version.stdout.decode().strip(),
            "apparmor_restrict_unprivileged_userns": read("/proc/sys/kernel/apparmor_restrict_unprivileged_userns"),
            "unprivileged_userns_clone": read("/proc/sys/kernel/unprivileged_userns_clone"),
            "lsm": lsm, "landlock_in_lsm": "landlock" in lsm.split(","),
            "mechanism": "bubblewrap: user, mount, PID, network, IPC, UTS and cgroup namespaces; read-only root; "
                         "cleared environment; user namespaces disabled inside",
            "landlock": "not used (a Landlock domain cannot hold bubblewrap, and Landlock does not cover UDP)"}


# ---------------------------------------------------------------------------------------------------------------------
# Workers: copies, preflight, baselines and mutants


def _support_files(directory: Path) -> None:
    """The sandbox's synthetic /etc: one passwd/group entry for the harness's own ids, localhost, no resolver."""
    directory.mkdir(mode=0o700)
    uid, gid = os.getuid(), os.getgid()
    files = {"passwd": f"mutation:x:{uid}:{gid}:mutation:/nonexistent:/bin/sh\n", "group": f"mutation:x:{gid}:\n",
             "hosts": "127.0.0.1 localhost\n::1 localhost\n",
             "nsswitch.conf": "passwd: files\ngroup: files\nhosts: files\n"}
    for name, text in files.items():
        (directory / name).write_text(text, encoding="ascii")
        (directory / name).chmod(0o444)


def source_manifest(repo: Path, allow_dirty: bool) -> tuple[list[str], dict[str, str]]:
    """Rule 2: every tracked and untracked, non-ignored file (`git ls-files -co --exclude-standard`), with its state.
    Symlinks must stay inside the tree; untracked files with credential-like names are refused."""
    tracked = set(zlist(git(repo, "ls-files", "-z")))
    listed = zlist(git(repo, "ls-files", "-z", "-co", "--exclude-standard"))
    files, manifest = [], {}
    for rel in sorted(set(listed)):
        path = repo / rel
        if not os.path.lexists(path):
            continue
        if rel not in tracked and CREDENTIAL_FILE.search(rel):
            raise HarnessError(f"refused: the untracked file {rel} looks like a credential and is never copied")
        if rel not in tracked and not allow_dirty:
            raise HarnessError("the repository has untracked files (use --allow-dirty to copy them)")
        if path.is_symlink():
            target = os.readlink(path)
            resolved = os.path.normpath(os.path.join(os.path.dirname(rel), target))
            if os.path.isabs(target) or resolved.startswith(".."):
                raise HarnessError(f"refused: the symlink {rel} -> {target} leaves the tree")
        elif not path.is_file():
            raise HarnessError(f"refused: {rel} is not a regular file or symlink")
        files.append(rel)
        manifest[rel] = entry_state(path)
    return files, manifest


def build_copy(repo: Path, files: list[str], manifest: dict[str, str], copy: Path) -> dict[str, str]:
    """A standalone copy (no Git metadata, nothing ignored, no bytecode), verified entry by entry against the
    manifest; returns its complete pristine state (with directories)."""
    if copy.exists():
        shutil.rmtree(copy)
    copy.mkdir(mode=0o700)
    for rel in files:
        source, target = repo / rel, copy / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), target)
        else:
            shutil.copyfile(source, target, follow_symlinks=False)
            os.chmod(target, stat.S_IMODE(source.lstat().st_mode))
    state = tree_state(copy)
    files_only = {rel: value for rel, value in state.items() if not value.startswith("d:")}
    if files_only != manifest:
        raise IntegrityError(f"the copy {copy} differs from the source manifest: "
                             f"{state_changes(manifest, files_only)[:5]}")
    return state


class Worker:
    """One scratch copy and its sandbox; runs preflight, baselines and mutants, keeping the evidence."""

    def __init__(self, campaign: Campaign, index: int) -> None:
        self.campaign, self.index = campaign, index
        self.dir = campaign.setup.scratch / f"w{index}"
        self.sandbox = Sandbox(campaign.plan, self.dir, campaign.registry)
        self.pristine: dict[str, str] = {}

    def build(self) -> None:
        """(Re)build the copy from the original repository, verified against the campaign's source manifest."""
        self.dir.mkdir(mode=0o700, exist_ok=True)
        for part in SCRATCH_PARTS[1:]:
            (self.dir / part).mkdir(mode=0o700, exist_ok=True)
        self.pristine = build_copy(self.campaign.setup.repo, self.campaign.files, self.campaign.manifest,
                                   self.sandbox.copy)

    def pytest_argv(self, selection: tuple[str, ...], collect: bool = False) -> list[str]:
        """The pytest command: no bytecode, no cache provider, the worker's own basetemp and JUnit report."""
        argv = [self.campaign.plan.python, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "-rfEsx",
                "--color=no", f"--basetemp={self.sandbox.basetemp}"]
        argv += ["--collect-only"] if collect else [f"--junitxml={self.sandbox.junit}", "-o", "junit_family=xunit2"]
        for test, _ in self.campaign.inventory_exclusions:
            argv += ["--deselect", test]
        return argv + list(selection)

    def execute(self, kind: str, argv: list[str], expected: dict[str, str], where: Path,
                **kwargs: Any) -> RunRecord:
        """One sandboxed run in the copy, its file system check against *expected*, and its evidence."""
        run = self.sandbox.run(kind, argv, cwd=self.sandbox.copy, timeout=self.campaign.setup.config.timeout,
                               **kwargs)
        run.changes += state_changes(expected, tree_state(self.sandbox.copy))
        if kind.startswith("tests"):
            run.report = parse_junit(self.sandbox.junit)
        self.campaign.keep(where, run, self.sandbox.junit if kind.startswith("tests") else None)
        if run.changes:
            self.build()      # never reuse a copy that changed unexpectedly (its evidence is kept above)
        return run

    def preflight(self, where: Path) -> dict[str, Any]:
        """The four isolation canaries (plus AF_UNIX and the launch confirmation), before any mutant."""
        return run_preflight(self, where)

    def import_check(self, rel: str, expected: dict[str, str], where: Path) -> RunRecord:
        """Import the module of *rel* from the copy inside the sandbox (exit 3 when the import raised)."""
        module, root = module_name(self.sandbox.copy, rel)
        argv = [self.campaign.plan.python, "-I", "-B", "-c", IMPORT_CHECK, module, str(self.sandbox.copy / root)]
        return self.execute("import", argv, expected, where)

    def baseline(self, label: str, selections: dict[str, tuple[str, ...]],
                 modules: list[str]) -> list[dict[str, Any]]:
        """Rule 3/7 and D6: every selection must collect at least one test, run completely, and pass entirely
        (no failure, error or skip); every mutated module must import unmutated."""
        results = []
        for name, selection in selections.items():
            where = self.campaign.evidence / label / f"w{self.index}" / name
            collected = self.execute("collect", self.pytest_argv(selection, collect=True), self.pristine,
                                     where / "1-collect")
            ids = [line for line in collected.stdout.decode(errors="replace").splitlines() if "::" in line]
            run = self.execute("tests", self.pytest_argv(selection), self.pristine, where / "2-tests")
            verdict = judge(run, self.campaign.expected.get(selection, frozenset(run.report.get("outcomes", {}))))
            ok = (verdict.outcome == "SURVIVED" and collected.returncode == 0 and not run_signals(collected)
                  and len(ids) == len(run.report["outcomes"]) > 0)   # the final baseline: the first one's exact tests
            results.append({"worker": self.index, "selection": name, "ok": ok, "detail": verdict.detail,
                            "collected": len(ids), "executed": run.report.get("counts", {}),
                            "collect_problems": collected.problems, "tests": sorted(run.report.get("outcomes", {}))})
        for rel in modules:
            where = self.campaign.evidence / label / f"w{self.index}" / f"import-{rel.replace('/', '_')}"
            run = self.import_check(rel, self.pristine, where)
            ok = run.returncode == 0 and not run.problems and not run.changes and b"IMPORTED " in run.stdout
            results.append({"worker": self.index, "module": rel, "ok": ok, "detail": f"exit {run.returncode}"})
        return results

    def mutant(self, mutant: Mutant) -> dict[str, Any]:
        """Apply, verify, import-check, test (twice for a kill candidate), restore, and re-run on the restored copy."""
        return run_mutant(self, mutant)


def run_signals(run: RunRecord) -> list[str]:
    """Infrastructure signals of a non-test run (collect-only, import check)."""
    found = ["timeout"] * run.timed_out + ["isolation"] * bool(run.problems) + ["filesystem"] * bool(run.changes)
    if not run.timed_out and (run.returncode is None or not 0 <= run.returncode <= 5):
        found.append("abnormal-termination")
    return found + ["af-unix"] * run.af_unix


def _listeners() -> tuple[list[tuple[str, socket.socket]], list[list[Any]]]:
    """Harness-side TCP and UDP endpoints (plain and DNS-shaped) on loopback and on every local IPv4 address."""
    addresses = [(socket.AF_INET, "127.0.0.1")]
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
            probe.bind(("::1", 0))
        addresses.append((socket.AF_INET6, "::1"))
    except OSError:
        pass
    for _, name in socket.if_nameindex():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                packed = fcntl.ioctl(probe.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))  # SIOCGIFADDR
            except OSError:
                continue
        address = socket.inet_ntoa(packed[20:24])
        if not address.startswith("127."):
            addresses.append((socket.AF_INET, address))
    sockets, endpoints = [], []
    for family, address in addresses:
        for kind in ("tcp", "udp", "dns-tcp", "dns-udp"):
            sock = socket.socket(family, socket.SOCK_STREAM if kind.endswith("tcp") else socket.SOCK_DGRAM)
            sock.bind((address, 0))
            if kind.endswith("tcp"):
                sock.listen(8)
            sock.setblocking(False)
            sockets.append((f"{kind} {address}", sock))
            endpoints.append([kind, int(family), address, sock.getsockname()[1]])
    return sockets, endpoints


def _arrived(sockets: list[tuple[str, socket.socket]]) -> list[str]:
    """Endpoints that received a connection or a datagram."""
    reached = []
    for label, sock in sockets:
        try:
            if sock.type == socket.SOCK_STREAM:
                conn, _ = sock.accept()
                conn.close()
            else:
                sock.recvfrom(65536)
            reached.append(label)
        except (BlockingIOError, OSError):
            pass
    return reached


DNS_QUERY = (b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"           # a DNS A query
             b"\x0fmutation-canary\x07invalid\x00\x00\x01\x00\x01").hex()
CANARY_NAMES = ("MUTATION_CANARY", "FC_MUTATION_CANARY", "GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY",
                "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY")


def run_preflight(worker: Worker, where: Path) -> dict[str, Any]:
    """Run the canaries in *worker*'s sandbox. Positive controls are taken first (the harness reaches its own
    endpoints and reads its own sentinels); each class then passes only if every one of its checks does."""
    plan, sandbox, nonce = worker.campaign.plan, worker.sandbox, secrets.token_hex(12)
    sockets, endpoints = _listeners()
    sentinels = []
    try:
        for home in plan.real_homes:
            sentinel = home / f".mutation-harness-sentinel-{nonce}"
            with open(sentinel, "x", encoding="ascii") as handle:
                handle.write(f"synthetic sentinel {nonce}\n")
            sentinels.append(sentinel)
        controls = _positive_controls(sockets, endpoints, sentinels, nonce)
        exposed = [*plan.exposed, worker.dir]
        args = {"nonce": nonce, "env_keys": sorted(sandbox.env()), "parent_names": list(CANARY_NAMES),
                "home": str(sandbox.home), "write_denied": ["/", "/usr", "/etc", "/dev", "/proc/sys",
                                                            *map(str, plan.exposed), str(worker.dir.parent)],
                "write_allowed": [str(sandbox.copy), str(sandbox.home), "/tmp", "/dev/shm", str(worker.dir / "j")],
                "sentinels": [str(s) for s in sentinels], "protected": [str(p) for p in plan.protected],
                "home_entries": {str(h): sorted({p.relative_to(h).parts[0] for p in exposed if within(p, h) and p != h})
                                 for h in plan.real_homes},
                "root_entries": sorted({"usr", "etc", "proc", "dev", "tmp", *ROOT_LINKS,
                                        *(p.parts[1] for p in exposed)}),
                "endpoints": endpoints, "dns_query": DNS_QUERY,
                "bwrap": shutil.which("bwrap", path=SYSTEM_PATH) or "/usr/bin/bwrap",
                "socket_path": f"{sandbox.basetemp}/{'s' * (plan.socket_reserve - 1)}"}
        launcher_env = {"PATH": SYSTEM_PATH, **{name: f"canary-{nonce}" for name in CANARY_NAMES}}
        run = worker.execute("canary", [plan.python, "-I", "-B", "-c", CANARY, json.dumps(args)], worker.pristine,
                             where, enforce=False, launcher_env=launcher_env)
        reached = _arrived(sockets)
    finally:
        for _, sock in sockets:
            sock.close()
        for sentinel in sentinels:
            sentinel.unlink()
    return evaluate_preflight(run, reached, controls)


def _positive_controls(sockets: list[tuple[str, socket.socket]], endpoints: list[list[Any]],
                       sentinels: list[Path], nonce: str) -> list[dict[str, Any]]:
    """Unsandboxed, the harness reaches every endpoint and reads every sentinel: a canary that then fails to reach
    or read them inside the sandbox measures the sandbox, not a broken endpoint."""
    controls = []
    for (label, _), (kind, family, address, port) in zip(sockets, endpoints):
        with socket.socket(family, socket.SOCK_STREAM if kind.endswith("tcp") else socket.SOCK_DGRAM) as sock:
            sock.settimeout(3)
            try:
                if kind.endswith("tcp"):
                    sock.connect((address, port))
                else:
                    sock.sendto(b"control", (address, port))
                ok = True
            except OSError:
                ok = False
        controls.append({"check": f"harness reaches {label}:{port}", "ok": ok})
    time.sleep(0.2)
    received = set(_arrived(sockets))
    for control, (label, _) in zip(controls, sockets):
        control["ok"] = control["ok"] and label in received
    for sentinel in sentinels:
        controls.append({"check": f"harness reads {sentinel}",
                         "ok": sentinel.read_text(encoding="ascii").strip().endswith(nonce)})
    return controls


def evaluate_preflight(run: RunRecord, reached: list[str], controls: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine the canary's own checks with the launch verification and the harness-side observations."""
    try:
        found = json.loads(run.stdout.decode(errors="replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        found = {}
    classes: dict[str, Any] = {}
    for name in ("environment", "filesystem", "production-state", "network", "af-unix"):
        checks = list(found.get(name, []))
        if name == "network":
            checks.append({"check": "no endpoint outside the sandbox received anything", "ok": not reached,
                           "detail": str(reached)})
        if name == "filesystem":
            checks.append({"check": "the copy is unchanged after the canary", "ok": not run.changes,
                           "detail": str(run.changes[:5])})
        classes[name] = {"ok": bool(checks) and all(c["ok"] for c in checks), "checks": checks}
    classes["launch"] = {"ok": not run.problems and run.returncode == 0 and not run.timed_out,
                         "checks": [{"check": "bubblewrap status and in-sandbox confirmation verified",
                                     "ok": not run.problems, "detail": "; ".join(run.problems)},
                                    {"check": "the canary exited normally", "ok": run.returncode == 0,
                                     "detail": f"exit {run.returncode}, stderr {run.stderr[-300:]!r}"}]}
    classes["controls"] = {"ok": bool(controls) and all(c["ok"] for c in controls), "checks": controls}
    nested = found.get("nested", {})
    return {"passed": all(c["ok"] for c in classes.values()), "classes": classes,
            "nested_sandbox": {"available": nested.get("returncode") == 0, **nested}}


def run_mutant(worker: Worker, mutant: Mutant) -> dict[str, Any]:
    """Rules 4-6 for one mutant. The copy is restored and verified (hash and whole tree) whatever happens."""
    campaign, copy = worker.campaign, worker.sandbox.copy
    where = campaign.evidence / "mutants" / mutant.id
    result: dict[str, Any] = {**mutant.record(), "outcome": None, "infrastructure_class": None, "classes": [],
                              "failing_tests": [], "runs": []}
    path = copy / mutant.file
    if (mutant.file not in worker.pristine or path.is_symlink() or not path.is_file()
            or not within(Path(os.path.realpath(path)), copy)):
        return {**result, "outcome": "INVALID", "detail": "not applicable: not a regular file of the copied tree"}
    original = path.read_bytes()
    if worker.pristine.get(mutant.file, "").rsplit(":", 1)[-1] != sha256(original):
        raise IntegrityError(f"{mutant.id}: the copy's {mutant.file} differs from its manifest before mutation")
    mutated, why = apply_mutation(original, mutant)
    result.update(original_sha256=sha256(original))
    if mutated is None:
        return {**result, "outcome": "INVALID", "detail": why}
    diff = "".join(difflib.unified_diff(original.decode(errors="replace").splitlines(True),
                                        mutated.decode(errors="replace").splitlines(True),
                                        f"a/{mutant.file}", f"b/{mutant.file}", n=2))
    where.mkdir(parents=True, exist_ok=True)
    (where / "mutation.diff").write_text(diff, encoding="utf-8")
    expected = dict(worker.pristine)
    expected[mutant.file] = worker.pristine[mutant.file].rsplit(":", 1)[0] + f":{sha256(mutated)}"
    result.update(mutated_sha256=sha256(mutated))
    verdict: Verdict | None = None
    try:
        path.write_bytes(mutated)
        if path.read_bytes() != mutated or mutant.replacement.encode() not in path.read_bytes():
            return {**result, "outcome": "INVALID", "detail": "the mutation was not applied as intended"}
        verdict = _mutated_runs(worker, mutant, expected, where, result)
    finally:
        _restore(worker, mutant, path, original)
    result["restored"] = True
    if isinstance(verdict, Verdict):
        restored = None
        if verdict.outcome == "KILL-CANDIDATE":
            rerun = worker.execute("tests-restored", worker.pytest_argv(mutant.selection), worker.pristine,
                                   where / "4-restored-tests")
            restored = judge(rerun, campaign.expected[mutant.selection])
            if restored.outcome == "SURVIVED" and not set(verdict.failing) <= {
                    t for t, o in rerun.report["outcomes"].items() if o == "passed"}:
                restored = Verdict("INCONCLUSIVE", "the failing tests did not pass again")
            result["runs"].append(_run_summary(rerun, restored))
        outcome, infra_class, detail = classify(verdict, restored)
        result.update(outcome=outcome, infrastructure_class=infra_class, detail=detail,
                      classes=list(verdict.classes) or ([] if restored is None else list(restored.classes)),
                      failing_tests=list(verdict.failing) if outcome == "KILLED" else [])
    return result


def _mutated_runs(worker: Worker, mutant: Mutant, expected: dict[str, str], where: Path,
                  result: dict[str, Any]) -> Verdict | None:
    """The import check and the test run of the applied mutant; INVALID is recorded in *result* directly."""
    imported = worker.import_check(mutant.file, expected, where / "1-import")
    signals = run_signals(imported)
    result["runs"].append(_run_summary(imported, None))
    if signals:
        return Verdict("INFRASTRUCTURE", f"in the import check: {', '.join(signals)}; exit {imported.returncode}; "
                                         f"{'; '.join(imported.problems[:3])}", tuple(signals))
    if imported.returncode == 3:
        tail = imported.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["?"]
        result.update(outcome="INVALID", detail=f"the mutant makes its module unimportable: {tail[0][:300]}")
        return None
    if imported.returncode != 0 or b"IMPORTED " not in imported.stdout:
        return Verdict("INFRASTRUCTURE", f"the import check ended with exit {imported.returncode}",
                       ("collection",))
    if worker.campaign.stop.is_set():
        return Verdict("INCONCLUSIVE", "the campaign was aborted before the tests ran")
    run = worker.execute("tests", worker.pytest_argv(mutant.selection), expected, where / "2-tests")
    verdict = judge(run, worker.campaign.expected[mutant.selection])
    result["runs"].append(_run_summary(run, verdict))
    if verdict.outcome != "KILL-CANDIDATE":
        return verdict
    return _repeat(worker, mutant, expected, where, result, verdict)


def _repeat(worker: Worker, mutant: Mutant, expected: dict[str, str], where: Path, result: dict[str, Any],
            first: Verdict) -> Verdict:
    """Attribution: a kill candidate's tests run a second time with the mutant still applied; only the tests that
    failed in both runs can be attributed to the mutation (a flaky failure never makes a kill)."""
    repeat = worker.execute("tests-repeat", worker.pytest_argv(mutant.selection), expected, where / "3-repeat-tests")
    again = judge(repeat, worker.campaign.expected[mutant.selection])
    result["runs"].append(_run_summary(repeat, again))
    if again.outcome == "INFRASTRUCTURE":
        return Verdict("INFRASTRUCTURE", f"in the repeated run with the mutant: {again.detail}", again.classes)
    stable = tuple(sorted(set(first.failing) & set(again.failing)))
    if again.outcome != "KILL-CANDIDATE" or not stable:
        return Verdict("INCONCLUSIVE", f"the failure did not repeat with the mutant ({again.outcome}: {again.detail})")
    result["unstable_failures"] = sorted(set(first.failing) ^ set(again.failing))
    return Verdict("KILL-CANDIDATE", f"{len(stable)} tests failed in both runs with the mutant", failing=stable)


def _restore(worker: Worker, mutant: Mutant, path: Path, original: bytes) -> None:
    """Rule 6: write the original back and verify its hash and the whole copy; rebuild the copy if anything else
    changed; a restoration that cannot be verified stops the campaign."""
    if path.is_file() and not path.is_symlink():
        path.write_bytes(original)
    if not path.is_file() or path.is_symlink() or sha256(path.read_bytes()) != sha256(original):
        raise IntegrityError(f"{mutant.id}: {mutant.file} could not be restored (hash mismatch)")
    if tree_state(worker.sandbox.copy) != worker.pristine:
        worker.build()


def signal_name(returncode: int | None) -> str | None:
    """The signal that ended a sandboxed process (bubblewrap reports 128+N; a direct child -N)."""
    number = -returncode if returncode is not None and returncode < 0 else (
        returncode - 128 if returncode is not None and 128 < returncode < 128 + 65 else 0)
    try:
        return signal.Signals(number).name if number else None
    except ValueError:
        return f"signal {number}"


def _run_summary(run: RunRecord, verdict: Verdict | None) -> dict[str, Any]:
    return {"kind": run.kind, "exit": run.returncode, "signal": signal_name(run.returncode),
            "stderr_tail": run.stderr[-400:].decode(errors="replace"), "timed_out": run.timed_out,
            "isolation": "verified" if not run.problems else "FAILED", "isolation_problems": run.problems,
            "af_unix": run.af_unix, "filesystem_changes": run.changes[:50],
            "report": {"counts": run.report.get("counts"), "problems": run.report.get("problems")}
            if run.report else None,
            "verdict": None if verdict is None else {"outcome": verdict.outcome, "detail": verdict.detail,
                                                     "classes": list(verdict.classes)}}


# ---------------------------------------------------------------------------------------------------------------------
# Campaign


class Campaign:  # pylint: disable=too-many-instance-attributes
    """One harness invocation (preflight or run): setup, workers, evidence and the final verdict."""

    def __init__(self, config: Config, inventory: Inventory | None) -> None:
        self.setup = validate(config)
        self.inventory = inventory
        self.evidence = self.setup.evidence
        self.registry = Registry()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.files: list[str] = []
        self.manifest: dict[str, str] = {}
        self.expected: dict[tuple[str, ...], frozenset[str]] = {}
        self.results: dict[str, dict[str, Any]] = {}
        self.threads: list[threading.Thread] = []
        self.record: dict[str, Any] = {"schema": RESULTS_SCHEMA}
        self.timing: dict[str, Any] = {"started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "runs": {}}
        self.plan = Plan(**self.setup.plan_parts, protected=self.setup.protected,
                         support=self.setup.scratch / "s", socket_reserve=config.socket_reserve,
                         host_ns=host_namespaces(), weaken=frozenset(config.weaken))

    @property
    def inventory_exclusions(self) -> tuple[tuple[str, str], ...]:
        """The inventory's documented test exclusions (deselected in every run)."""
        return self.inventory.exclusions if self.inventory else ()

    def keep(self, where: Path, run: RunRecord, junit: Path | None) -> None:
        """Rule 8: a run's command, output, launcher status, confirmation, report and file system changes."""
        where.mkdir(parents=True, exist_ok=True)
        write_json(where / "command.json", {"kind": run.kind, "argv": display_argv(run.argv),
                                            "environment": run.env, "sandbox": run.sandbox_argv})
        (where / "stdout.txt").write_bytes(run.stdout)
        (where / "stderr.txt").write_bytes(run.stderr)
        write_json(where / "launch.json", {"exit": run.returncode, "timed_out": run.timed_out,
                                           "launcher_status": run.launcher, "confirmation": run.confirmation,
                                           "isolation_problems": run.problems, "seconds": run.seconds,
                                           "filesystem_changes": run.changes})
        if junit is not None and junit.is_file() and not junit.is_symlink():
            shutil.copyfile(junit, where / "junit.xml")
        with self.lock:
            self.timing["runs"][str(where.relative_to(self.evidence))] = run.seconds

    def execute(self, mode: str) -> int:
        """Run the campaign; the original repository is fingerprinted before and after, whatever happens."""
        setup = self.setup
        setup.evidence.mkdir(mode=0o700, exist_ok=True)
        before = repo_fingerprint(setup.repo)
        write_json(self.evidence / "original-fingerprint-before.json", before)
        status = EXIT_FAILED
        previous = signal.signal(signal.SIGTERM, _interrupt) if threading.current_thread() is threading.main_thread() \
            else None
        try:
            status = self._execute(mode, before)
        except KeyboardInterrupt:
            self._abort()
            self.record["aborted"] = "interrupted"
        except HarnessError as exc:
            self._abort()
            self.record["aborted" if isinstance(exc, IntegrityError) else "refused"] = str(exc)
            status = exc.status
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)
            status = self._finish(before, status)
        return status

    def _abort(self) -> None:
        """Stop every worker and kill every running sandbox; the workers restore their copies on the way out."""
        self.stop.set()
        self.registry.kill_all()
        for thread in self.threads:
            thread.join(120)

    def _execute(self, mode: str, before: dict[str, Any]) -> int:
        setup, record = self.setup, self.record
        dirty = [line for line in before["status"] if not line.startswith("!! ")]
        if dirty and not setup.config.allow_dirty:
            raise HarnessError(f"the repository is dirty ({len(dirty)} entries; use --allow-dirty): {dirty[:3]}")
        record.update(mode=mode, repository={"path": str(setup.repo), "head": before["head"],
                                             "git_dirs": [str(p) for p in setup.git_dirs], "dirty": dirty},
                      harness_sha256=sha256(Path(__file__).read_bytes()), host=host_report(self.plan.bwrap),
                      toolchain={"python": self.plan.python, **setup.interpreter},
                      isolation={"protected": [str(p) for p in self.plan.protected], "path": self.plan.path,
                                 "exposed_read_only": ["/usr", *map(str, self.plan.exposed)],
                                 "real_homes": [str(p) for p in self.plan.real_homes]},
                      settings={"workers": setup.config.workers, "timeout": setup.config.timeout,
                                "only": list(setup.config.only), "socket_reserve": setup.config.socket_reserve})
        if self.inventory is not None:
            record["inventory"] = self._inventory_record()
            shutil.copyfile(setup.config.inventory, self.evidence / "inventory.json")
        record["isolation"]["sandbox_command"] = Sandbox(self.plan, setup.scratch / "w0", self.registry).command(
            setup.scratch / "w0" / "r", 4, {})[:-2] + ["<bootstrap>", "<arguments>"]
        self.files, self.manifest = source_manifest(setup.repo, setup.config.allow_dirty)
        write_json(self.evidence / "copy-manifest.json", {"files": len(self.files), "manifest": self.manifest,
                                                          "digest": sha256(json.dumps(self.manifest).encode())})
        setup.scratch.mkdir(mode=0o700, exist_ok=True)
        _support_files(self.plan.support)
        workers = [Worker(self, index) for index in range(setup.config.workers)]
        for worker in workers:
            worker.build()
        record["preflight"] = {}
        for worker in workers:
            found = worker.preflight(self.evidence / "preflight" / f"w{worker.index}")
            write_json(self.evidence / "preflight" / f"w{worker.index}" / "preflight.json", found)
            record["preflight"][f"w{worker.index}"] = {
                "passed": found["passed"], "classes": {k: {"ok": v["ok"]} for k, v in found["classes"].items()},
                "nested_sandbox": {"available": found["nested_sandbox"]["available"]}}
        if not all(p["passed"] for p in record["preflight"].values()):
            record["refused"] = "isolation could not be established: no mutant was executed"
            return EXIT_REFUSED
        record["toolchain"]["pytest"] = self._pytest_version(workers[0])
        if mode == "preflight":
            return EXIT_OK
        return self._campaign(workers)

    def _inventory_record(self) -> dict[str, Any]:
        inventory = self.inventory
        assert inventory is not None
        selected = self._selected()
        static = _static_nested(self.setup.repo, [m for m in selected if m.active])
        return {"name": inventory.name, "sha256": inventory.sha256, "security_sensitive": inventory.security_sensitive,
                "exclusions": [{"test": t, "reason": r} for t, r in inventory.exclusions],
                "unsupported_suites": [{"suite": s, "reason": r} for s, r in inventory.unsupported_suites],
                "duplicates": inventory.duplicates(), "suites_referencing_bubblewrap": static,
                "selected": [m.id for m in selected]}

    def _selected(self) -> list[Mutant]:
        assert self.inventory is not None
        wanted = set(self.setup.config.only)
        unknown = wanted - {m.id for m in self.inventory.mutants}
        if unknown:
            raise HarnessError(f"--only names unknown mutants: {sorted(unknown)}", EXIT_USAGE)
        return [m for m in self.inventory.mutants if not wanted or m.id in wanted]

    def _pytest_version(self, worker: Worker) -> str:
        run = worker.execute("version", [self.plan.python, "-B", "-c", "import pytest; print(pytest.__version__)"],
                             worker.pristine, self.evidence / "preflight" / "pytest-version")
        return run.stdout.decode(errors="replace").strip() if not run.problems and run.returncode == 0 else "?"

    def _campaign(self, workers: list[Worker]) -> int:
        record, inventory = self.record, self.inventory
        assert inventory is not None
        selected = self._selected()
        unsupported = {suite for suite, _ in inventory.unsupported_suites}
        runnable = [m for m in selected if m.active and not unsupported & set(m.suites)]
        selections = {f"S{n + 1}": s for n, s in enumerate(sorted({m.selection for m in runnable}))}
        record["selections"] = {name: list(s) for name, s in selections.items()}
        record["commands"] = {name: workers[0].pytest_argv(s) for name, s in selections.items()}
        self._check_exclusions(workers[0], selections)
        modules = sorted({m.file for m in runnable})
        record["baseline_before"] = [r for w in workers for r in w.baseline("baseline-before", selections, modules)]
        if not record["baseline_before"] or not all(r["ok"] for r in record["baseline_before"]):
            record["aborted"] = "the unmutated baseline failed: no mutant was applied"
            return EXIT_BASELINE
        for name, selection in selections.items():
            sets = {tuple(r["tests"]) for r in record["baseline_before"] if r.get("selection") == name}
            if len(sets) != 1:
                record["aborted"] = f"the workers' baselines of {name} executed different tests"
                return EXIT_BASELINE
            self.expected[selection] = frozenset(sets.pop())
        self.results.update({m.id: {**m.record(), "outcome": None} for m in selected if not m.active})
        for mutant in selected:
            if mutant.active and unsupported & set(mutant.suites):
                self.results[mutant.id] = {**mutant.record(), "outcome": "INCONCLUSIVE", "infrastructure_class": None,
                                           "detail": "a suite cannot run under full isolation (unsupported_suites); "
                                                     "not run", "runs": []}
        self._run_workers(workers, runnable)
        if self.stop.is_set():
            return EXIT_FAILED
        record["copies_restored"] = {f"w{w.index}": tree_state(w.sandbox.copy) == w.pristine for w in workers}
        record["baseline_after"] = [r for w in workers for r in w.baseline("baseline-after", selections, [])]
        return EXIT_OK

    def _check_exclusions(self, worker: Worker, selections: dict[str, tuple[str, ...]]) -> None:
        """D6: every excluded test must exist (an exclusion never silently drops more than it names)."""
        inventory = self.inventory
        assert inventory is not None
        if not inventory.exclusions:
            return
        argv = [a for a in worker.pytest_argv(tuple(sorted({s for sel in selections.values() for s in sel})),
                                              collect=True) if a]
        while "--deselect" in argv:
            index = argv.index("--deselect")
            del argv[index:index + 2]
        run = worker.execute("collect", argv, worker.pristine, self.evidence / "exclusions")
        collected = set(run.stdout.decode(errors="replace").splitlines())
        missing = [test for test, _ in inventory.exclusions if test not in collected]
        if run.problems or missing:
            raise HarnessError(f"excluded tests that the selections do not collect: {missing}", EXIT_BASELINE)

    def _run_workers(self, workers: list[Worker], mutants: list[Mutant]) -> None:
        work: queue.Queue[Mutant] = queue.Queue()
        for mutant in mutants:
            work.put(mutant)
        failures: list[BaseException] = []

        def loop(worker: Worker) -> None:
            while not self.stop.is_set():
                try:
                    mutant = work.get_nowait()
                except queue.Empty:
                    return
                started = time.monotonic()
                try:
                    result = worker.mutant(mutant)
                except IntegrityError as exc:
                    failures.append(exc)
                    self.stop.set()
                    return
                except Exception as exc:  # pylint: disable=broad-exception-caught  # a harness failure never kills
                    result = {**mutant.record(), "outcome": "INCONCLUSIVE", "infrastructure_class": None,
                              "detail": f"harness exception: {type(exc).__name__}: {exc}", "runs": []}
                with self.lock:
                    self.results[mutant.id] = result
                    self.timing.setdefault("mutants", {})[mutant.id] = {
                        "worker": worker.index, "seconds": round(time.monotonic() - started, 3)}
                print(f"{mutant.id:24s} {result['outcome']:15s} {result.get('detail', '')[:150]}", flush=True)

        self.threads = [threading.Thread(target=loop, args=(w,), daemon=True) for w in workers]
        for thread in self.threads:
            thread.start()
        while any(t.is_alive() for t in self.threads):
            for thread in self.threads:
                thread.join(0.5)
        if failures:
            raise failures[0]

    def _finish(self, before: dict[str, Any], status: int) -> int:
        """Fingerprint the original repository again, write the results, and decide the exit status."""
        if "before-final-fingerprint" in self.setup.config.hooks:
            self.setup.config.hooks["before-final-fingerprint"](self.setup.repo)
        after = repo_fingerprint(self.setup.repo)
        write_json(self.evidence / "original-fingerprint-after.json", after)
        record = self.record
        record["original_repository"] = {"before": before["digest"], "after": after["digest"],
                                         "identical": before == after}
        if self.results:
            record["mutants"] = [self.results[key] for key in sorted(self.results)]
        mutants = record.get("mutants", [])
        outcomes = {name: sorted(m["id"] for m in mutants if m.get("outcome") == name) for name in OUTCOMES}
        record["counts"] = {name: len(ids) for name, ids in outcomes.items()}
        record["infrastructure_counts"] = {c: sum(1 for m in mutants if m.get("infrastructure_class") == c)
                                           for c in INFRASTRUCTURE_CLASSES}
        survivors = [m for m in mutants if m.get("outcome") == "SURVIVED"]
        record["survivors"] = {"equivalent": [m["id"] for m in survivors if m.get("equivalent")],
                               "undispositioned": [m["id"] for m in survivors if not m.get("equivalent")]}
        record["equivalence_contradicted"] = [m["id"] for m in mutants
                                              if m.get("equivalent") and m.get("outcome") == "KILLED"]
        record["kill_set"] = outcomes["KILLED"]
        record["partial"] = bool(self.setup.config.only)
        baseline_after_ok = bool(record.get("baseline_after")) and all(r["ok"] for r in record["baseline_after"])
        restored = all(record.get("copies_restored", {"-": False}).values())
        unresolved = outcomes["INFRASTRUCTURE"] + outcomes["INCONCLUSIVE"]
        record["unresolved"] = sorted(unresolved)
        if status == EXIT_OK and record.get("mode") == "run":
            if not baseline_after_ok or not restored:
                record["aborted"] = "the final baseline failed or a copy was not restored"
                status = EXIT_FAILED
            elif unresolved:
                status = EXIT_UNRESOLVED
            elif (record["survivors"]["undispositioned"] or outcomes["INVALID"]
                  or record["equivalence_contradicted"] or record["partial"]):
                status = EXIT_FINDINGS
        if not record["original_repository"]["identical"]:
            record["aborted"] = "the original repository changed during the campaign"
            status = EXIT_FAILED
        record["acceptable_as_evidence"] = (record.get("mode") == "run" and status in (EXIT_OK, EXIT_FINDINGS)
                                            and not record["partial"])
        record["dispositions_complete"] = record["acceptable_as_evidence"] and status == EXIT_OK
        record["exit_status"] = status
        write_json(self.evidence / "results.json", record)
        self.timing["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        write_json(self.evidence / "timing.json", self.timing)
        (self.evidence / "report.md").write_text(render_report(record), encoding="utf-8")
        return status


def _interrupt(_signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt


def _static_nested(repo: Path, mutants: list[Mutant]) -> list[str]:
    """Suites whose source mentions bubblewrap: they may need a nested sandbox, which this harness never offers."""
    found = set()
    for suite in {s.split("::", 1)[0] for m in mutants for s in m.suites}:
        path = repo / suite
        files = sorted(path.rglob("*.py")) if path.is_dir() else [path] if path.is_file() else []
        if any(b"bwrap" in f.read_bytes() or b"bubblewrap" in f.read_bytes() for f in files):
            found.add(suite)
    return sorted(found)


def render_report(record: dict[str, Any]) -> str:
    """The human-readable summary of results.json."""
    lines = [f"# Mutation campaign: {record.get('inventory', {}).get('name', record.get('mode', '?'))}", "",
             f"- exit status: {record.get('exit_status')}; acceptable as evidence: "
             f"{record.get('acceptable_as_evidence')}; dispositions complete: {record.get('dispositions_complete')}",
             f"- repository: {record.get('repository', {}).get('head')}; original repository byte-identical: "
             f"{record.get('original_repository', {}).get('identical')}",
             f"- isolation: {record.get('host', {}).get('mechanism')}"]
    for key in ("refused", "aborted"):
        if key in record:
            lines.append(f"- **{key}**: {record[key]}")
    for name, preflight in record.get("preflight", {}).items():
        lines.append(f"- preflight {name}: {'passed' if preflight['passed'] else 'FAILED'} ("
                     + ", ".join(f"{c} {'ok' if v['ok'] else 'FAILED'}" for c, v in preflight["classes"].items())
                     + f"); nested sandbox available: {preflight['nested_sandbox']['available']}")
    for key in ("baseline_before", "baseline_after"):
        if key in record:
            lines.append(f"- {key}: {'all passed' if all(r['ok'] for r in record[key]) else 'FAILED'} "
                         f"({len(record[key])} checks)")
    if "counts" in record:
        lines += ["", "## Outcomes", "", "| outcome | count |", "|---|---|"]
        lines += [f"| {k} | {v} |" for k, v in record["counts"].items()]
        lines += ["", "Infrastructure classes: " + ", ".join(f"{k} {v}" for k, v in
                                                              record["infrastructure_counts"].items())]
        lines += [f"Survivors: equivalent {record['survivors']['equivalent']}, "
                  f"undispositioned {record['survivors']['undispositioned']}"]
    if record.get("mutants"):
        lines += ["", "## Mutants", "", "| id | outcome | class | detail |", "|---|---|---|---|"]
        lines += [f"| {m['id']} | {m.get('outcome') or m['status']} | {m.get('infrastructure_class') or ''} | "
                  f"{(m.get('detail') or m.get('reason') or '').replace('|', '/')[:200]} |" for m in record["mutants"]]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------------------------------
# check and compare


def check_inventory(repo: Path, inventory: Inventory) -> dict[str, Any]:
    """Static validation against the repository's working tree (read-only): every active mutant must apply."""
    problems, report = {}, {}
    for mutant in inventory.mutants:
        if not mutant.active:
            continue
        path = repo / mutant.file
        if path.is_symlink() or not path.is_file():
            problems[mutant.id] = "not applicable: not a regular file"
            continue
        mutated, why = apply_mutation(path.read_bytes(), mutant)
        if mutated is None:
            problems[mutant.id] = why
        for suite in mutant.suites:
            if not (repo / suite.split("::", 1)[0]).exists():
                problems[mutant.id] = f"suite not found: {suite}"
    report.update(problems=problems, duplicates=inventory.duplicates(), mutants=len(inventory.mutants),
                  active=sum(1 for m in inventory.mutants if m.active))
    return report


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """R6/MC3: inventory equivalence and kill set after ⊇ kill set before."""
    problems = []
    for name, result in (("before", before), ("after", after)):
        if result.get("schema") != RESULTS_SCHEMA:
            problems.append(f"the {name} file is not a {RESULTS_SCHEMA} result")
        elif not result.get("acceptable_as_evidence"):
            problems.append(f"the {name} campaign is not acceptable evidence (exit {result.get('exit_status')}, "
                            f"partial {result.get('partial')})")
    old = {m["id"]: m for m in before.get("mutants", [])}
    new = {m["id"]: m for m in after.get("mutants", [])}
    missing, added = sorted(set(old) - set(new)), sorted(set(new) - set(old))
    retargeted, unexplained = [], []
    for mutant_id in sorted(set(old) & set(new)):
        was, now = old[mutant_id], new[mutant_id]
        if (was["file"], was["target"]) != (now["file"], now["target"]):
            source = (now.get("retargets") or {}).get("from")
            (retargeted if source == {"file": was["file"], "target": was["target"]} else unexplained).append(mutant_id)
    lost, accounted = [], []
    for mutant_id in sorted(m for m, v in old.items() if v.get("outcome") == "KILLED"):
        now = new.get(mutant_id)
        if now is None:
            lost.append({"id": mutant_id, "after": "missing"})
        elif now["status"] == "superseded":
            by = new.get(now["superseded_by"], {})
            entry = {"id": mutant_id, "after": f"superseded by {now['superseded_by']} ({by.get('outcome')})"}
            (accounted if by.get("outcome") == "KILLED" else lost).append(entry)
        elif now["status"] == "retired":
            accounted.append({"id": mutant_id, "after": f"retired: {now['reason']} (approval: {now['approval']})"})
        elif now.get("outcome") != "KILLED":
            lost.append({"id": mutant_id, "after": now.get("outcome")})
    equivalent = not (missing or added or unexplained)
    report = {"schema": COMPARISON_SCHEMA, "problems": problems, "missing": missing, "added": added,
              "retargeted": retargeted, "unexplained_target_changes": unexplained,
              "kill_set_before": sorted(m for m, v in old.items() if v.get("outcome") == "KILLED"),
              "kill_set_after": sorted(m for m, v in new.items() if v.get("outcome") == "KILLED"),
              "lost_kills": lost, "accounted_by_supersession_or_retirement": accounted,
              "inventories_equivalent": equivalent, "kill_set_preserved": not lost}
    report["passed"] = equivalent and not lost and not problems
    return report


# ---------------------------------------------------------------------------------------------------------------------
# Command line


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mutation_harness.py", description=__doc__.split("\n\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="validate an inventory against the repository (read-only)")
    check.add_argument("--repo", required=True)
    check.add_argument("--inventory", required=True)
    for name in ("preflight", "run"):
        sub = commands.add_parser(name, help=f"{name} (isolated, evidence kept)")
        for option in ("--repo", "--scratch", "--python", "--evidence"):
            sub.add_argument(option, required=True)
        if name == "run":
            sub.add_argument("--inventory", required=True)
            sub.add_argument("--workers", type=int, default=1)
            sub.add_argument("--timeout", type=float, default=900.0)
            sub.add_argument("--only", default="")
        sub.add_argument("--allow-dirty", action="store_true")
        sub.add_argument("--protect", action="append", default=[])
        sub.add_argument("--expose-ro", action="append", default=[])
        sub.add_argument("--path", action="append", default=[], dest="path_dirs")
        sub.add_argument("--socket-reserve", type=int, default=SOCKET_RESERVE)
    comp = commands.add_parser("compare", help="compare two campaigns' results (R6)")
    for option in ("--before", "--after", "--out"):
        comp.add_argument(option, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = _parser().parse_args(argv)
    try:
        if args.command == "check":
            repo = absolute(args.repo, "--repo")
            report = check_inventory(repo, load_inventory(absolute(args.inventory, "--inventory")))
            print(json.dumps(report, indent=2, sort_keys=True))
            return EXIT_OK if not report["problems"] else EXIT_FINDINGS
        if args.command == "compare":
            try:
                before = json.loads(absolute(args.before, "--before").read_text(encoding="utf-8"))
                after = json.loads(absolute(args.after, "--after").read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise HarnessError(f"unreadable results: {exc}", EXIT_USAGE) from exc
            out = absolute(args.out, "--out")
            if out.exists():
                raise HarnessError(f"{out} exists (evidence is never overwritten)")
            report = compare(before, after)
            write_json(out, report)
            print(json.dumps({k: report[k] for k in ("passed", "inventories_equivalent", "kill_set_preserved",
                                                      "missing", "added", "lost_kills")}, sort_keys=True))
            return EXIT_OK if report["passed"] else EXIT_FINDINGS
        config = Config(repo=Path(args.repo), scratch=Path(args.scratch), python=args.python,
                        evidence=Path(args.evidence), allow_dirty=args.allow_dirty,
                        protect=tuple(Path(p) for p in args.protect), expose_ro=tuple(Path(p) for p in args.expose_ro),
                        path_dirs=tuple(args.path_dirs), socket_reserve=args.socket_reserve)
        inventory = None
        if args.command == "run":
            config.inventory = absolute(args.inventory, "--inventory")
            config.workers, config.timeout = args.workers, args.timeout
            config.only = tuple(i for i in args.only.split(",") if i)
            inventory = load_inventory(config.inventory)
        status = Campaign(config, inventory).execute(args.command)
        print(f"exit status {status}; evidence: {config.evidence}")
        return status
    except HarnessError as exc:
        print(f"mutation_harness: {exc}", file=sys.stderr)
        return exc.status


if __name__ == "__main__":
    sys.exit(main())
