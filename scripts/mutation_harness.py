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

Isolation. Every test process runs in a bubblewrap sandbox (all namespaces, a cleared environment, a read-only root,
only the worker's scratch directory writable), verified by canaries before any mutant and again at every launch. There
is no degraded mode. The harness reaches sandbox-writable paths only after the sandbox is confirmed terminated, never
through a symlink (else the scratch directory is quarantined); the first infrastructure, integrity or harness failure
stops the campaign; test identities, not counts, are compared from the baseline's collection to the final baseline.

Exit status of run: 0 a valid campaign whose every survivor is dispositioned as equivalent; 1 a valid campaign with
findings (an undispositioned survivor, an INVALID mutant, a contradicted equivalence claim, or a partial --only run);
2 usage or inventory error; 3 refused before any mutant (unsafe configuration, isolation not established); 4 a
baseline failed, no mutant was applied; 5 a mutant ended INFRASTRUCTURE (the campaign stopped there) or INCONCLUSIVE;
6 the campaign failed (the original repository changed, a copy could not be restored, a sandbox's termination could
not be confirmed, an integrity failure or a harness exception, the final baseline failed, or an interruption).
check: 0 every active mutant applies, 1 otherwise. preflight: 0 or 3. compare: 0 both results are consistent, the
inventories are strictly equivalent, test coverage is preserved and the kill set is preserved (R1), 1 otherwise.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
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
REPORT_FILE, COLLECTED_FILE = "report.xml", "collected.json"    # written by pytest / the collector into <scratch>/j
REPORT_LIMIT = 64 * 1024 * 1024      # the largest test report the harness reads
MAX_DEPTH = 256                      # the deepest directory nesting the harness walks in a copy
ROOT_LINKS = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
WEAKENINGS = frozenset({"keep-env", "share-net", "share-pid", "writable-root", "expose-home", "expose-protected"})
NOFOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class HarnessError(Exception):
    """A refusal: the command does not start, or stops, with the given exit status."""

    def __init__(self, message: str, status: int = EXIT_REFUSED) -> None:
        super().__init__(message)
        self.status = status


class IntegrityError(HarnessError):
    """A copy or the original repository cannot be kept in its verified state: the campaign stops."""

    def __init__(self, message: str) -> None:
        super().__init__(message, EXIT_FAILED)


class ContainmentError(Exception):
    """A sandbox-writable path is not what the harness created (a symlink, a special file, a replaced directory)."""


class Aborted(Exception):
    """The campaign is stopping: this run was killed by the stop, or no new sandbox may start."""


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
    """One file system entry of the ORIGINAL repository, as compared in fingerprints: type, permission bits and content
    hash or link target. (Sandbox-writable paths are read only through tree_state and read_beneath.)"""
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return f"l:{os.readlink(path)}"
    if stat.S_ISDIR(info.st_mode):
        return f"d:{mode:o}"
    if stat.S_ISREG(info.st_mode):
        return f"f:{mode:o}:{sha256(path.read_bytes())}"
    return f"o:{info.st_mode:o}"


# ---------------------------------------------------------------------------------------------------------------------
# Sandbox-writable paths (R2). The parent harness runs OUTSIDE the sandbox, so everything a sandbox could have written
# (the worker's scratch directory: the copy, HOME, basetemp, reports, /tmp, /dev/shm) is reached only after its
# sandbox is confirmed terminated, never through a symbolic link, and only through directories whose identity
# (device and inode) the harness recorded when it created them. Only regular files are read or written.


def identity(info: os.stat_result) -> tuple[int, int]:
    """The device and inode of a file system entry."""
    return info.st_dev, info.st_ino


def open_dir(path: Path, expected: tuple[int, int] | None = None) -> int:
    """A directory file descriptor for *path*, which must be a real directory (not a symlink), with *expected*'s
    identity when given."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW)
    except OSError as exc:
        raise ContainmentError(f"{path} is not a directory the harness created ({exc.strerror})") from exc
    if expected is not None and identity(os.fstat(fd)) != expected:
        os.close(fd)
        raise ContainmentError(f"{path} was replaced by another directory")
    return fd


def _open_at(directory: int, name: str, flags: int, listed: os.stat_result | None = None) -> int:
    """Open *name* in *directory* without following a symlink; it must be the entry that was listed (if given)."""
    try:
        fd = os.open(name, flags | NOFOLLOW, dir_fd=directory)
    except OSError as exc:
        raise ContainmentError(f"{name}: {exc.strerror}") from exc
    if listed is not None and identity(os.fstat(fd)) != identity(listed):
        os.close(fd)
        raise ContainmentError(f"{name} changed while it was read")
    return fd


def _relative_parts(rel: str) -> tuple[str, ...]:
    parts = Path(rel).parts
    if not parts or os.path.isabs(rel) or any(part in (".", "..") for part in parts):
        raise ContainmentError(f"not a clean relative path: {rel!r}")
    return parts


def open_beneath(root: Path, expected: tuple[int, int] | None, rel: str, flags: int) -> int | None:
    """Open the regular file *rel* below *root* component by component, never following a symlink; it must be a regular
    file of the harness's user with one link. None when the file itself does not exist (a missing or substituted
    directory on the way is a ContainmentError)."""
    parts = _relative_parts(rel)
    fd = open_dir(root, expected)
    try:
        for part in parts[:-1]:
            child = _open_at(fd, part, os.O_RDONLY | os.O_DIRECTORY)
            os.close(fd)
            fd = child
        try:
            target = os.open(parts[-1], flags | NOFOLLOW, dir_fd=fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ContainmentError(f"{rel}: {exc.strerror}") from exc
    finally:
        os.close(fd)
    info = os.fstat(target)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        os.close(target)
        raise ContainmentError(f"{rel} is not a regular file of the harness (mode {info.st_mode:o}, "
                               f"{info.st_nlink} links, owner {info.st_uid})")
    return target


def read_beneath(root: Path, expected: tuple[int, int] | None, rel: str, limit: int = REPORT_LIMIT) -> bytes | None:
    """The contents of the regular file *rel* below *root* (see open_beneath); None when it does not exist."""
    fd = open_beneath(root, expected, rel, os.O_RDONLY)
    if fd is None:
        return None
    try:
        if os.fstat(fd).st_size > limit:
            raise ContainmentError(f"{rel} is larger than {limit} bytes")
        chunks = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
            if sum(map(len, chunks)) > limit:
                raise ContainmentError(f"{rel} is larger than {limit} bytes")
        return b"".join(chunks)
    finally:
        os.close(fd)


def write_beneath(root: Path, expected: tuple[int, int] | None, rel: str, data: bytes) -> None:
    """Overwrite the existing regular file *rel* below *root* (see open_beneath); it is truncated only after the
    checks, so a substituted file is never touched."""
    fd = open_beneath(root, expected, rel, os.O_WRONLY)
    if fd is None:
        raise ContainmentError(f"{rel} is missing")
    try:
        os.ftruncate(fd, 0)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


def _digest_fd(fd: int) -> str:
    digest = hashlib.sha256()
    while chunk := os.read(fd, 1 << 20):
        digest.update(chunk)
    return digest.hexdigest()


def tree_state(root: Path, expected: tuple[int, int] | None = None) -> dict[str, str]:
    """Every entry below *root* (directories, files, links), by relative path, in entry_state's format. Nothing is
    followed: *root* must be a real directory (with *expected*'s identity), every directory is entered through its
    parent's descriptor and must be the one listed, only regular files are opened; otherwise ContainmentError."""
    state: dict[str, str] = {}
    fd = open_dir(root, expected)
    try:
        _walk(fd, "", state, 0)
    except OSError as exc:
        raise ContainmentError(f"{root} cannot be read safely: {exc}") from exc
    finally:
        os.close(fd)
    return state


def _walk(fd: int, prefix: str, state: dict[str, str], depth: int) -> None:
    if depth > MAX_DEPTH:
        raise ContainmentError(f"{prefix} is nested deeper than {MAX_DEPTH} directories")
    with os.scandir(fd) as entries:
        names = sorted(entry.name for entry in entries)
    for name in names:
        rel, info = prefix + name, os.stat(name, dir_fd=fd, follow_symlinks=False)
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            state[rel] = f"d:{mode:o}"
            child = _open_at(fd, name, os.O_RDONLY | os.O_DIRECTORY, info)
            try:
                _walk(child, rel + "/", state, depth + 1)
            finally:
                os.close(child)
        elif stat.S_ISLNK(info.st_mode):
            state[rel] = f"l:{os.readlink(name, dir_fd=fd)}"
        elif stat.S_ISREG(info.st_mode):
            handle = _open_at(fd, name, os.O_RDONLY, info)
            try:
                state[rel] = f"f:{mode:o}:{_digest_fd(handle)}"
            finally:
                os.close(handle)
        else:
            state[rel] = f"o:{info.st_mode:o}"


def remove_entry(parent: Path, name: str) -> None:
    """Remove *parent*/*name* without following it: a real directory with shutil.rmtree (which never follows a
    symlink inside the tree), anything else (a symlink, a special file) with unlink."""
    path = parent / name
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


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
class Entry:
    """A documented test-selection entry: an exclusion, an unsupported suite or a coverage reduction."""

    subject: str
    reason: str
    approval: str | None = None

    def record(self, field: str) -> dict[str, Any]:
        """The entry as written in the inventory."""
        return {field: self.subject, "reason": self.reason,
                **({"approval": self.approval} if self.approval is not None else {})}


@dataclasses.dataclass(frozen=True)
class Inventory:
    """A validated mutant inventory."""

    name: str
    security_sensitive: bool
    mutants: tuple[Mutant, ...]
    exclusions: tuple[Entry, ...]
    unsupported_suites: tuple[Entry, ...]
    coverage_reductions: tuple[Entry, ...]
    sha256: str
    text: str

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
        if (not isinstance(source, dict) or not {"from", "reason"} <= set(retargets) <= {"from", "reason", "approval"}
                or set(source) != {"file", "target", "replacement"}
                or not all(isinstance(v, str) and (v or k == "replacement") for k, v in source.items())):
            raise HarnessError(f"{where}: 'retargets' must be {{\"from\": {{\"file\", \"target\", \"replacement\"}}, "
                               "\"reason\", optional \"approval\"}", EXIT_USAGE)
        _text(retargets, "reason", f"{where} retargets")
        if "approval" in retargets:
            _text(retargets, "approval", f"{where} retargets")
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


def _documented(data: dict[str, Any], key: str, field: str, approval: str) -> tuple[Entry, ...]:
    """The entries of *key*; *approval* is 'never', 'optional' or 'required'. A subject may occur only once."""
    found: list[Entry] = []
    entries = data.get(key, [])
    if not isinstance(entries, list):
        raise HarnessError(f"'{key}' must be a list", EXIT_USAGE)
    keys = {field, "reason"} | ({"approval"} if approval != "never" else set())
    for entry in entries:
        if not isinstance(entry, dict) or not {field, "reason"} <= set(entry) <= keys or (
                approval == "required" and "approval" not in entry):
            raise HarnessError(f"'{key}' entries must be {{\"{field}\", \"reason\""
                               + {"never": "", "optional": ", optional \"approval\"", "required": ", \"approval\""}
                               [approval] + "}", EXIT_USAGE)
        found.append(Entry(_relative(_text(entry, field, key), key), _text(entry, "reason", key),
                           _text(entry, "approval", key) if "approval" in entry else None))
    subjects = [e.subject for e in found]
    if len(set(subjects)) != len(subjects):
        raise HarnessError(f"'{key}' names an entry twice: {sorted({s for s in subjects if subjects.count(s) > 1})}",
                           EXIT_USAGE)
    return tuple(found)


def load_inventory(path: Path) -> Inventory:
    """Read and validate an inventory file (see parse_inventory)."""
    return parse_inventory(path.read_bytes(), str(path))


def parse_inventory(raw: bytes, where: str) -> Inventory:
    """Validate an inventory: unknown keys, duplicate ids and malformed entries are refused."""
    try:
        text = raw.decode("utf-8")
        data = json.loads(text)
    except ValueError as exc:
        raise HarnessError(f"{where}: not UTF-8 JSON: {exc}", EXIT_USAGE) from exc
    allowed = {"schema", "name", "security_sensitive", "mutants", "exclusions", "unsupported_suites",
               "coverage_reductions", "description"}
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or set(data) - allowed:
        raise HarnessError(f"{where}: not a {SCHEMA} inventory (or unknown keys)", EXIT_USAGE)
    if not isinstance(data.get("security_sensitive"), bool):
        raise HarnessError(f"{where}: 'security_sensitive' must be true or false", EXIT_USAGE)
    entries = data.get("mutants")
    if not isinstance(entries, list) or not entries:
        raise HarnessError(f"{where}: 'mutants' must be a non-empty list", EXIT_USAGE)
    mutants = [_mutant(entry, index) for index, entry in enumerate(entries)]
    ids = [m.id for m in mutants]
    duplicate_ids = sorted({i for i in ids if ids.count(i) > 1})
    if duplicate_ids:
        raise HarnessError(f"{where}: duplicate mutant ids {duplicate_ids}", EXIT_USAGE)
    active = {m.id for m in mutants if m.active}
    for mutant in mutants:
        if mutant.status == "superseded" and mutant.superseded_by not in active:
            raise HarnessError(f"mutant {mutant.id}: superseded_by must name an active mutant", EXIT_USAGE)
    return Inventory(_text(data, "name", where), data["security_sensitive"],
                     tuple(sorted(mutants, key=lambda m: m.id)),
                     _documented(data, "exclusions", "test", "optional"),
                     _documented(data, "unsupported_suites", "suite", "never"),
                     _documented(data, "coverage_reductions", "test", "required"), sha256(raw), text)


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


def _sandbox_collector() -> None:  # pragma: no cover - runs inside the sandbox
    """Collect (pytest --collect-only, arguments argv[2:]) and write each item's node id and the identity its JUnit
    entry would carry, computed by the installed pytest's own functions, as JSON to argv[1]. pytest.main sees what
    `python -m pytest` would (sys.path[0] is the working directory); a difference could only fail the baseline's
    identity check."""
    # pylint: disable=import-outside-toplevel,reimported
    import json as _json
    import os as _os
    import sys as _sys

    import pytest as _pytest
    from _pytest.junitxml import bin_xml_escape, mangle_test_address

    class Collected:  # pylint: disable=too-few-public-methods
        """The plugin that records the final item list (after --deselect and every modifyitems hook)."""

        @staticmethod
        def pytest_collection_finish(session: Any) -> None:
            """Write [node id, JUnit identity] for every item."""
            found = []
            for item in session.items:
                names = mangle_test_address(item.nodeid)
                found.append([item.nodeid, ".".join(names[:-1]) + "::" + bin_xml_escape(names[-1])])
            with open(_sys.argv[1], "x", encoding="utf-8") as handle:
                _json.dump(found, handle)

    _sys.path[0] = _os.getcwd()
    _sys.exit(int(_pytest.main(_sys.argv[2:], plugins=[Collected()])))


def _sandbox_source(function: Callable[[], None]) -> str:
    return "from typing import Any\n" + textwrap.dedent(inspect.getsource(function)) + f"\n{function.__name__}()\n"


BOOTSTRAP = _sandbox_source(_sandbox_bootstrap)
CANARY = _sandbox_source(_sandbox_canary)
COLLECTOR = _sandbox_source(_sandbox_collector)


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
    containment: list[str] = dataclasses.field(default_factory=list)
    aborted: bool = False         # killed because the campaign is stopping (never judged)
    reaped: bool = True           # the sandbox's init (and with it its whole PID namespace) is confirmed gone
    termination: str = ""         # the evidence for it, or why it is not confirmed (_Launch.finish)
    collected: list[list[str]] | None = None
    collection_problems: list[str] = dataclasses.field(default_factory=list)

    @property
    def af_unix(self) -> bool:
        """Whether the run hit the AF_UNIX socket path limit."""
        return bool(AF_UNIX_ERROR.search(self.stdout) or AF_UNIX_ERROR.search(self.stderr))


@contextlib.contextmanager
def _signals_deferred() -> Any:
    """In the main thread, SIGINT and SIGTERM arriving inside the block are handled when it ends (R6): an interruption
    never falls between starting a sandbox and registering it. Elsewhere a no-op (Python handles signals in the main
    thread only)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending: list[int] = []
    previous = {n: signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM) if signal.getsignal(n) is not None}
    for number in previous:
        signal.signal(number, lambda n, _frame: pending.append(n))
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        for number in pending[:1]:
            if callable(previous[number]):
                previous[number](number, None)
            elif previous[number] != signal.SIG_IGN:
                signal.raise_signal(number)


class Registry:
    """Every sandbox of the campaign by the scratch directory that owns it: the running ones, killed by a stop, and
    whether each is confirmed terminated. Launch and stop (close) take the same lock: no sandbox starts after close
    (R6)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[Any, str] = {}
        self._unconfirmed: list[tuple[str, str]] = []
        self.closed = False
        self.launched = 0
        self.terminated = 0

    def launch(self, owner: str, start: Callable[[Callable[[Any], None]], Any]) -> Any:
        """Start a sandbox for *owner* unless the campaign is stopping (Aborted). *start* receives the registration and
        calls it the moment the sandbox's process exists, before any initialization that could fail (R5.1)."""
        def register(item: Any) -> None:
            self._live[item] = owner
            self.launched += 1
        with self._lock, _signals_deferred():
            if self.closed:
                raise Aborted("the campaign is stopping: no new sandbox is started")
            return start(register)

    def discard(self, item: Any, owner: str, label: str, terminated: bool, basis: str) -> None:
        """Forget a finished sandbox, recording how its termination was confirmed (counting one never registered)."""
        with self._lock:
            if self._live.pop(item, None) is None:
                self.launched += 1
            if terminated:
                self.terminated += 1
            else:
                self._unconfirmed.append((owner, f"{label}: {basis}"))

    def close(self) -> None:
        """The stop transition: no new sandbox; every launched one (also one whose launch was in progress) is killed
        through its verified pidfd and its launcher."""
        with self._lock:
            self.closed = True
            live = list(self._live)
        for item in live:
            item.abort()

    def blocking(self, owner: str) -> str | None:
        """Why *owner*'s scratch directory may not be touched (a registered or unconfirmed sandbox), whatever its
        thread."""
        with self._lock:
            running = sum(1 for o in self._live.values() if o == owner)
            found = [f"running: {running} sandbox(es)"] if running else []
            found += [text for o, text in self._unconfirmed if o == owner]
        return "; ".join(found) or None

    def summary(self) -> dict[str, Any]:
        """Launched and confirmed-terminated sandboxes."""
        with self._lock:
            return {"launched": self.launched, "confirmed_terminated": self.terminated,
                    "running": len(self._live), "unconfirmed": [text for _, text in self._unconfirmed]}


class _Launch:  # pylint: disable=too-many-instance-attributes
    """One bubblewrap process: its status report, its sandbox's verified pidfd, and its termination. Its readers start
    on the pipes before the process exists, so that only the registration follows Popen (R5.1)."""

    def __init__(self, status_fd: int, conf_fd: int) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        self.records: list[dict[str, Any]] = []
        self.confirmation, self.lock = b"", threading.Lock()
        # aborted: killed by the campaign's stop; signalled: the harness killed the launcher (its exit then proves
        # nothing); init_gone: the reported init no longer existed; status_closed: every writer closed the channel
        self.aborted = self.signalled = self.init_gone = self.status_closed = False
        self.settled: tuple[bool, str] | None = None
        self.pidfd: int | None = None
        self.child_pid: int | None = None
        self.pid_namespace = ""
        self._threads = [threading.Thread(target=target, args=(fd,), daemon=True)
                         for target, fd in ((self._status, status_fd), (self._confirm, conf_fd))]
        for index, thread in enumerate(self._threads):
            try:
                thread.start()
            except BaseException:
                for fd in (status_fd, conf_fd)[index:]:   # not owned by a started reader (one ends at end of file)
                    os.close(fd)
                raise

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
        self.status_closed = True

    def _open_pidfd(self, obj: dict[str, Any]) -> None:
        """A pidfd for the sandbox's init, verified to be the process in the namespace bubblewrap reported."""
        self.child_pid = int(obj["child-pid"])
        self.pid_namespace = f"pid:[{obj.get('pid-namespace')}]"
        try:
            pidfd = os.pidfd_open(self.child_pid)
        except ProcessLookupError:      # reaped already: a PID is reused only after its process was reaped
            self.init_gone = True
            return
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
        if self.proc is not None and self.proc.returncode is None:
            self.signalled = True
            self.proc.kill()

    def abort(self) -> None:
        """Kill the sandbox because the campaign is stopping (its run is then never judged)."""
        self.aborted = True
        self.kill()

    def finish(self, deadline: float) -> tuple[bool, str]:
        """Wait for the readers; whether the sandbox is confirmed terminated, and the evidence (R5), positive only:
        'pidfd' (its init's verified pidfd became readable: a PID namespace's init exits only after every other process
        of it was killed and reaped), 'init gone', 'exit-code' (written once the init has exited), or 'no sandbox'
        (bubblewrap ended by itself, never signalled, its status channel closed, no sandbox reported). A killed launcher
        confirms nothing; nor would a /proc scan (namespace inodes are reused)."""
        for thread in self._threads:
            thread.join(max(0.1, deadline - time.monotonic()))
        if self.signalled:          # being stopped: an init reported only after the kill is killed through its pidfd
            self.kill()
        with self.lock:
            pidfd, self.pidfd = self.pidfd, None
        if pidfd is not None:
            try:
                poller = select.poll()
                poller.register(pidfd, select.POLLIN)
                if poller.poll(max(100, int((deadline - time.monotonic()) * 1000))):
                    return True, "pidfd"
            finally:
                os.close(pidfd)
        if self.init_gone or any("exit-code" in r for r in self.records):
            return True, "init gone" if self.init_gone else "exit-code"
        ended = self.proc is not None and self.proc.poll() is not None and self.proc.returncode >= 0
        if ended and not self.signalled and self.status_closed and not any("child-pid" in r for r in self.records):
            return True, "no sandbox"
        return False, ("the harness killed the launcher and never saw the sandbox's init exit" if self.signalled
                       else "the sandbox's init was never seen to exit")


class Sandbox:
    """The bubblewrap sandbox of one worker: its scratch directory, environment and launch verification."""

    def __init__(self, plan: Plan, directory: Path, registry: Registry) -> None:
        self.plan, self.dir, self.registry = plan, directory, registry
        self.copy, self.home, self.basetemp = directory / "r", directory / "h", directory / "t"
        self.junit = directory / "j" / REPORT_FILE
        self.collected = directory / "j" / COLLECTED_FILE
        self.identities: dict[str, tuple[int, int]] = {}    # "." (the worker directory) and its parts but "t"
        self.quarantined: str | None = None                  # why this scratch directory is never touched again

    def quarantine(self, reason: str) -> None:
        """R5: a sandbox of this directory is not confirmed terminated: nothing below it is ever touched by the
        harness."""
        if self.quarantined is None:
            self.quarantined = reason

    def env(self) -> dict[str, str]:
        """The complete, allow-listed child environment."""
        home = str(self.home)
        return {"PATH": self.plan.path, "HOME": home, "USER": "mutation", "LOGNAME": "mutation", "LANG": "C.UTF-8",
                "TERM": "dumb", "TMPDIR": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0",
                "XDG_CONFIG_HOME": f"{home}/.config", "XDG_CACHE_HOME": f"{home}/.cache",
                "XDG_DATA_HOME": f"{home}/.local/share", "XDG_STATE_HOME": f"{home}/.local/state",
                "XDG_RUNTIME_DIR": f"{home}/.run", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": str(self.dir),
                "PWD": str(self.copy)}   # bubblewrap sets PWD itself (--chdir); every run starts in the copy

    def untouchable(self) -> str | None:
        """Why nothing below this directory may be touched: its quarantine, or an unconfirmed or still registered
        sandbox."""
        blocked = self.registry.blocking(self.dir.name)
        if blocked:
            self.quarantine(blocked)
        return self.quarantined

    def stray(self) -> list[str]:
        """Entries a run left in the worker directory itself (only the scratch parts belong there)."""
        if self.untouchable():
            raise IntegrityError(f"{self.dir} is quarantined: {self.quarantined}")
        fd = open_dir(self.dir, self.identities.get("."))
        try:
            return [entry for entry in sorted(os.listdir(fd)) if entry not in SCRATCH_PARTS]
        finally:
            os.close(fd)

    def create(self) -> None:
        """Create the worker directory (it must not exist) and record its identity."""
        self.dir.mkdir(mode=0o700)
        self.identities["."] = identity(self.dir.lstat())

    def own_directory(self) -> list[str]:
        """Problems of the worker directory itself (replaced, owner or mode changed, untouchable): nothing below is
        touched."""
        if self.untouchable():
            return [f"quarantined: {self.quarantined}"]
        try:
            info = self.dir.lstat()
        except OSError as exc:
            return [f"the worker directory cannot be examined: {exc.strerror}"]
        if not stat.S_ISDIR(info.st_mode) or identity(info) != self.identities.get("."):
            return ["the worker directory was replaced"]
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            return [f"the worker directory's owner or mode changed (uid {info.st_uid}, mode "
                    f"{stat.S_IMODE(info.st_mode):o})"]
        return []

    def containment(self) -> list[str]:
        """After a run whose sandbox is confirmed terminated: every scratch part must still be the real directory the
        harness created (the basetemp may be absent: pytest recreates it); anything else is a containment violation."""
        problems = self.own_directory()
        if problems:
            return problems
        for part in SCRATCH_PARTS:
            try:
                info = (self.dir / part).lstat()
            except FileNotFoundError:
                problems += [] if part == "t" else [f"<scratch>/{part} is missing"]
                continue
            if stat.S_ISLNK(info.st_mode):
                problems.append(f"<scratch>/{part} was replaced by a symlink to {os.readlink(self.dir / part)}")
            elif not stat.S_ISDIR(info.st_mode):
                problems.append(f"<scratch>/{part} was replaced by a special file or a file (mode {info.st_mode:o})")
            elif part in self.identities and identity(info) != self.identities[part]:
                problems.append(f"<scratch>/{part} was replaced by another directory")
        return problems

    def reset(self) -> None:
        """Fresh, empty HOME, basetemp, JUnit, /tmp and /dev/shm; strays removed; nothing followed or touched if
        untouchable."""
        problems = self.own_directory()
        if problems:
            raise IntegrityError(f"{self.dir}: {problems[0]}; nothing below it is touched")
        for entry in self.stray():
            remove_entry(self.dir, entry)
        for part in SCRATCH_PARTS[1:]:
            remove_entry(self.dir, part)
            if part != "t":
                (self.dir / part).mkdir(mode=0o700)
                self.identities[part] = identity((self.dir / part).lstat())

    def read_scratch(self, name: str) -> bytes | None:
        """A file the sandbox wrote into <scratch>/j (a report), read without following anything (read_beneath)."""
        if self.untouchable():
            raise IntegrityError(f"{self.dir} is quarantined: {self.quarantined}")
        return read_beneath(self.dir, self.identities.get("."), f"j/{name}")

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
        """Run *argv* in a fresh sandbox, killed and reaped on timeout or stop, its launch verified (verify_launch); the
        scratch directory is examined only by Worker.execute, once the sandbox is confirmed terminated."""
        if self.registry.closed:      # early; Registry.launch decides under its lock
            raise Aborted("the campaign is stopping: no new sandbox is started")
        record, label = RunRecord(kind, argv, env=self.env()), f"{self.dir.name} {kind}"
        self.reset()
        nonce, box = secrets.token_hex(16), []

        def start(register: Callable[[Any], None]) -> _Launch:
            conf_r, conf_w = os.pipe()
            status_r, status_w = os.pipe()
            boot = {"argv": argv, "cwd": str(cwd), "enforce": enforce, "env_keys": sorted(self.env()), "fd": conf_w,
                    "host_ns": self.plan.host_ns, "invisible": [str(p) for p in self.plan.protected], "nonce": nonce,
                    "uid": os.getuid()}
            command = self.command(cwd, status_w, boot)
            record.sandbox_argv = [*command[:-2], f"<bootstrap sha256={sha256(BOOTSTRAP.encode())}>", "<arguments>"]
            try:
                box.append(_Launch(status_r, conf_r))      # its readers start before the process exists
                box[0].proc = subprocess.Popen(  # pylint: disable=consider-using-with  # reaped by run/_stop
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    pass_fds=(conf_w, status_w), env=launcher_env or {"PATH": SYSTEM_PATH}, start_new_session=True)
                register(box[0])                          # accounted for the moment the process exists (R5.1)
            finally:                                      # the readers see end of file once the launcher has gone
                os.close(conf_w)
                os.close(status_w)
            return box[0]
        started = time.monotonic()
        try:
            launch = self.registry.launch(self.dir.name, start)
            try:
                record.stdout, record.stderr = launch.proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                record.timed_out = True
                record.stdout, record.stderr = self._stop(launch)
            terminated, record.termination = self._confirm(launch, label)
        except BaseException as exc:  # settled, then re-raised (as IntegrityError) or reported
            started_ok = bool(box) and box[0].proc is not None
            if not started_ok and isinstance(exc, OSError):
                record.problems = [f"the launcher could not be started: {exc}"]
                return record
            if started_ok:
                with contextlib.suppress(Exception):   # stopped, then confirmed terminated or quarantined
                    self._settle(box[0], label)
            if isinstance(exc, (HarnessError, Aborted)) or not isinstance(exc, Exception):
                raise
            state = f"quarantined: {self.quarantined}" if self.quarantined else "its termination is confirmed"
            state = f"after its launcher started: {state}" if started_ok else "nothing was started"
            raise IntegrityError(f"{label}: {type(exc).__name__}: {exc}; {state}") from exc
        record.seconds = round(time.monotonic() - started, 3)
        record.returncode, record.launcher = launch.proc.returncode, launch.records
        record.confirmation = launch.confirmation.decode(errors="replace")
        record.aborted, record.reaped = launch.aborted, terminated
        record.problems = verify_launch(record, nonce, self.plan.host_ns, terminated)
        return record

    @staticmethod
    def _stop(launch: _Launch) -> tuple[bytes, bytes]:
        """Kill a sandbox and reap its launcher, bounded (a launcher that does not end stays unconfirmed)."""
        launch.kill()
        try:
            return launch.proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            return b"", b""

    def _settle(self, launch: _Launch, label: str) -> None:
        """A run that failed after its launcher started: stopped, then confirmed or quarantined (_confirm decides:
        R5.1)."""
        try:
            if launch.settled is None:
                self._stop(launch)
        finally:
            self._confirm(launch, label)

    def _confirm(self, launch: _Launch, label: str) -> tuple[bool, str]:
        """Whether the sandbox is confirmed terminated (_Launch.finish), decided once; it is unregistered either way,
        and this scratch directory is quarantined when it is not, also when the decision itself fails (R5)."""
        if launch.settled is not None:
            return launch.settled
        terminated, basis = False, "termination handling failed"
        try:
            terminated, basis = launch.finish(time.monotonic() + 30)
        except BaseException as exc:
            basis = f"termination handling failed: {type(exc).__name__}: {exc}"
            raise
        finally:
            launch.settled = (terminated, basis)
            self.registry.discard(launch, self.dir.name, label, terminated, basis)
            if not terminated:
                self.quarantine(f"{label}: {basis} (launcher pid {launch.proc.pid}, sandbox init pid "
                                f"{launch.child_pid}, {launch.pid_namespace or 'no namespace reported'})")
        return terminated, basis


def display_argv(argv: list[str]) -> list[str]:
    """An argument list for the evidence, with the harness's own code strings replaced by their hashes."""
    names = {BOOTSTRAP: "bootstrap", CANARY: "canary", IMPORT_CHECK: "import check", COLLECTOR: "collector"}
    return [f"<{names[a]} sha256={sha256(a.encode())}>" if a in names else a for a in argv]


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


def parse_junit(source: Path | bytes | None) -> dict[str, Any]:
    """A pytest JUnit report (its bytes, already read safely, or a harness-written evidence file): every test id with
    its outcome, the counts, and whether the report is complete and consistent with itself (declared totals equal to
    the recorded test cases). A report with a document type declaration (entities) is refused unparsed."""
    report: dict[str, Any] = {"outcomes": {}, "problems": []}
    try:
        data = source.read_bytes() if isinstance(source, Path) else source
    except OSError as exc:
        data, report["problems"] = None, [f"no readable JUnit report: {exc.strerror}"]
    if data is None:
        report["problems"] = report["problems"] or ["no JUnit report"]
        return report
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        report["problems"].append("the JUnit report declares a document type or entities: not parsed")
        return report
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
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
    if run.changes or run.containment:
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
                       + (f"; containment: {'; '.join(run.containment[:3])}" if run.containment else "")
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
    if not shutil.rmtree.avoids_symlink_attacks:
        raise HarnessError("shutil.rmtree is not safe against symlink attacks on this platform: sandbox-written "
                           "scratch directories cannot be removed safely; nothing is run")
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


def build_copy(repo: Path, files: list[str], manifest: dict[str, str],
               parent: Path) -> tuple[dict[str, str], tuple[int, int]]:
    """A standalone copy <parent>/r (no Git metadata, nothing ignored, no bytecode), verified entry by entry against
    the manifest; returns its complete pristine state (with directories) and the copy root's identity. A previous
    copy is removed without following anything (remove_entry). Called only while no sandbox of the worker runs."""
    remove_entry(parent, "r")
    copy = parent / "r"
    copy.mkdir(mode=0o700)
    root = identity(copy.lstat())
    for rel in files:
        source, target = repo / rel, copy / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), target)
        else:
            shutil.copyfile(source, target, follow_symlinks=False)
            os.chmod(target, stat.S_IMODE(source.lstat().st_mode))
    state = tree_state(copy, root)
    files_only = {rel: value for rel, value in state.items() if not value.startswith("d:")}
    if files_only != manifest:
        raise IntegrityError(f"the copy {copy} differs from the source manifest: "
                             f"{state_changes(manifest, files_only)[:5]}")
    return state, root


def parse_collected(data: bytes | None) -> tuple[list[list[str]] | None, list[str]]:
    """The collector's record: [node id, JUnit identity] per collected test."""
    if data is None:
        return None, ["no collection record"]
    try:
        found = json.loads(data)
    except ValueError as exc:
        return None, [f"unreadable collection record: {exc}"]
    if not isinstance(found, list) or not all(isinstance(e, list) and len(e) == 2 and all(isinstance(s, str) for s in e)
                                              for e in found):
        return None, ["malformed collection record"]
    return found, []


def identity_problems(collected: list[list[str]], executed: frozenset[str]) -> list[str]:
    """R4: the collected tests (normalized to the identities their JUnit entries carry) must be exactly the executed
    tests: equal counts are not enough, and two collected tests may not share one identity."""
    nodeids, ids = [n for n, _ in collected], [i for _, i in collected]
    problems = []
    if len(set(nodeids)) != len(nodeids) or len(set(ids)) != len(ids):
        doubled = sorted({i for i in ids if ids.count(i) > 1} | {n for n in nodeids if nodeids.count(n) > 1})
        problems.append(f"collected test identities are not unique: {doubled[:5]}")
    only_collected, only_executed = sorted(set(ids) - executed), sorted(executed - set(ids))
    if only_collected or only_executed:
        problems.append(f"the collected and the executed test identities differ: collected only {only_collected[:5]} "
                        f"({len(only_collected)}), executed only {only_executed[:5]} ({len(only_executed)})")
    return problems


def collection_problems(collected: RunRecord, expected: frozenset[str] | None) -> list[str]:
    """R7: before any test run, a baseline collection must have ended normally in a verified sandbox without file system
    changes, with a valid record of unique identities (equal to the first baseline's, once there is one)."""
    problems = []
    if collected.returncode != 0 or run_signals(collected):
        problems.append(f"exit {collected.returncode}, {run_signals(collected) or 'no infrastructure signal'}"
                        + "".join(f"; {p}" for p in (collected.problems + collected.containment)[:3]))
    problems += collected.collection_problems
    if collected.collected is not None:
        identities = frozenset(i for _, i in collected.collected)
        problems += identity_problems(collected.collected, identities) + ["nothing was collected"] * (not identities)
        if expected is not None and identities != expected:
            problems += [f"other test identities than the first baseline's: {sorted(identities ^ expected)[:5]}"]
    return problems


class Worker:
    """One scratch copy and its sandbox; runs preflight, baselines and mutants, keeping the evidence."""

    def __init__(self, campaign: Campaign, index: int) -> None:
        self.campaign, self.index = campaign, index
        self.dir = campaign.setup.scratch / f"w{index}"
        self.sandbox = Sandbox(campaign.plan, self.dir, campaign.registry)
        self.pristine: dict[str, str] = {}

    def build(self) -> None:
        """(Re)build the copy from the original repository, verified against the source manifest (and the first build),
        only inside the worker directory the harness created and only while none of this worker's sandboxes runs."""
        if "." not in self.sandbox.identities:
            self.sandbox.create()
        problems = self.sandbox.own_directory()
        if problems:
            raise IntegrityError(f"{self.dir}: {problems[0]}; nothing below it is touched")
        state, self.sandbox.identities["r"] = build_copy(self.campaign.setup.repo, self.campaign.files,
                                                         self.campaign.manifest, self.dir)
        if self.pristine and state != self.pristine:
            raise IntegrityError(f"a rebuilt copy differs from the first: {state_changes(self.pristine, state)[:5]}")
        self.pristine = state

    def copy_state(self) -> dict[str, str] | None:
        """The copy's state, read without following anything through the recorded identities; None when it cannot
        be read safely (a containment violation)."""
        if self.sandbox.own_directory():
            return None
        try:
            return tree_state(self.sandbox.copy, self.sandbox.identities.get("r"))
        except ContainmentError:
            return None

    def _common_argv(self) -> list[str]:
        return ["-p", "no:cacheprovider", "-q", "-rfEsx", "--color=no", f"--basetemp={self.sandbox.basetemp}"]

    def _deselect(self, exclusions: bool = True) -> list[str]:
        inventory = self.campaign.inventory
        return [arg for entry in inventory.exclusions for arg in ("--deselect", entry.subject)] \
            if exclusions and inventory else []

    def pytest_argv(self, selection: tuple[str, ...]) -> list[str]:
        """The pytest command: no bytecode, no cache provider, the worker's own basetemp and JUnit report."""
        return [self.campaign.plan.python, "-B", "-m", "pytest", *self._common_argv(),
                f"--junitxml={self.sandbox.junit}", "-o", "junit_family=xunit2", *self._deselect(), *selection]

    def collect_argv(self, selection: tuple[str, ...], exclusions: bool = True) -> list[str]:
        """The collection command: the same options and deselections, through the collector (_sandbox_collector)."""
        return [self.campaign.plan.python, "-B", "-c", COLLECTOR, str(self.sandbox.collected), *self._common_argv(),
                "--collect-only", *self._deselect(exclusions), *selection]

    def execute(self, kind: str, argv: list[str], expected: dict[str, str], where: Path,
                **kwargs: Any) -> RunRecord:
        """One sandboxed run in the copy; only once its sandbox is confirmed terminated (else the directory is
        quarantined and the campaign stops): the containment check, the copy's state against *expected*, the reports
        (never followed) and the evidence. A changed copy is rebuilt; a run killed by the campaign's stop raises Aborted
        (evidence kept)."""
        run = self.sandbox.run(kind, argv, cwd=self.sandbox.copy, timeout=self.campaign.setup.config.timeout,
                               **kwargs)
        files: dict[str, bytes] = {}
        if not run.reaped:
            self.campaign.keep(where, run, files)
            raise IntegrityError(f"{self.dir.name} {kind}: the sandbox's termination is not confirmed "
                                 f"({run.termination}); {self.dir} is quarantined: nothing in it is inspected, "
                                 "restored or removed")
        run.containment = self.sandbox.containment()
        if not run.containment:
            run.changes += [f"+ <scratch>/{entry}" for entry in self.sandbox.stray()]
            try:
                run.changes += state_changes(expected, tree_state(self.sandbox.copy, self.sandbox.identities["r"]))
            except ContainmentError as exc:
                run.containment.append(f"the copy: {exc}")
        wanted = [REPORT_FILE] * kind.startswith("tests") + [COLLECTED_FILE] * (kind == "collect")
        for name in wanted if not (run.containment or run.aborted) else []:
            try:
                data = self.sandbox.read_scratch(name)
            except ContainmentError as exc:
                run.containment.append(f"<scratch>/j/{name}: {exc}")
                continue
            if data is not None:
                files[name] = data
        if REPORT_FILE in wanted:
            run.report = parse_junit(None if run.containment else files.get(REPORT_FILE))
        if COLLECTED_FILE in wanted:
            run.collected, run.collection_problems = parse_collected(
                None if run.containment else files.get(COLLECTED_FILE))
        self.campaign.keep(where, run, files)
        if run.changes or run.containment:
            self.build()      # never reuse a copy that changed unexpectedly (its evidence is kept above)
        if run.aborted:
            raise Aborted(f"{self.dir.name} {kind} was killed by the campaign's stop")
        return run

    def import_check(self, rel: str, expected: dict[str, str], where: Path) -> RunRecord:
        """Import the module of *rel* from the copy inside the sandbox (exit 3 when the import raised)."""
        module, root = module_name(self.sandbox.copy, rel)
        argv = [self.campaign.plan.python, "-I", "-B", "-c", IMPORT_CHECK, module, str(self.sandbox.copy / root)]
        return self.execute("import", argv, expected, where)

    def baseline(self, label: str, selections: dict[str, tuple[str, ...]],
                 modules: list[str]) -> list[dict[str, Any]]:
        """Rule 3/7, D6, R4, R7: every selection must collect (validated before the test run starts), run completely and
        pass entirely (no failure, error or skip) with executed identities equal to the collected ones and to the first
        baseline's; every mutated module must import unmutated. Stops at the first failed check (then the campaign:
        R3)."""
        results = []
        for name, selection in selections.items():
            where = self.campaign.evidence / label / f"w{self.index}" / name
            collected = self.execute("collect", self.collect_argv(selection), self.pristine, where / "1-collect")
            expected = self.campaign.expected.get(selection)
            problems = collection_problems(collected, expected)
            if problems:
                results.append({"worker": self.index, "selection": name, "ok": False, "tests": [],
                                "detail": "the collection failed; the tests were not started: " + "; ".join(problems),
                                "collected": len(collected.collected or []), "collect_problems": collected.problems})
                return results
            run = self.execute("tests", self.pytest_argv(selection), self.pristine, where / "2-tests")
            executed = frozenset(run.report.get("outcomes", {}))
            verdict = judge(run, executed if expected is None else expected)
            problems = [] if verdict.outcome == "SURVIVED" else [f"{verdict.outcome}: {verdict.detail}"]
            problems += identity_problems(collected.collected or [], executed)
            if not executed:
                problems.append("no test was executed")
            results.append({"worker": self.index, "selection": name, "ok": not problems,
                            "detail": "; ".join(problems) or verdict.detail,
                            "collected": len(collected.collected or []), "executed": run.report.get("counts", {}),
                            "collect_problems": collected.problems, "tests": sorted(executed)})
            if problems:
                return results
            self.campaign.expected.setdefault(selection, executed)
        for rel in modules:
            where = self.campaign.evidence / label / f"w{self.index}" / f"import-{rel.replace('/', '_')}"
            run = self.import_check(rel, self.pristine, where)
            ok = run.returncode == 0 and not run_signals(run) and b"IMPORTED " in run.stdout
            results.append({"worker": self.index, "module": rel, "ok": ok, "detail": f"exit {run.returncode}"})
            if not ok:
                return results
        return results



def run_signals(run: RunRecord) -> list[str]:
    """Infrastructure signals of a non-test run (collect-only, import check)."""
    found = (["timeout"] * run.timed_out + ["isolation"] * bool(run.problems)
             + ["filesystem"] * bool(run.changes or run.containment))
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
            checks.append({"check": "the copy and the scratch directory are unchanged after the canary",
                           "ok": not run.changes and not run.containment,
                           "detail": str(run.changes[:5] + run.containment[:5])})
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


def _copy_file(worker: Worker, rel: str, data: bytes | None = None) -> bytes | None:
    """Read (or, with *data*, overwrite) a regular file of the copy without following anything (read_beneath)."""
    copy, root = worker.sandbox.copy, worker.sandbox.identities.get("r")
    if data is not None:
        write_beneath(copy, root, rel, data)
    return read_beneath(copy, root, rel, limit=1 << 40)


def _original(worker: Worker, mutant: Mutant) -> bytes:
    """The unmutated file, read safely from the copy and verified against the manifest."""
    try:
        original = _copy_file(worker, mutant.file)
    except ContainmentError as exc:
        raise IntegrityError(f"{mutant.id}: the copy's {mutant.file} cannot be read safely: {exc}") from exc
    if original is None or worker.pristine[mutant.file].rsplit(":", 1)[-1] != sha256(original):
        raise IntegrityError(f"{mutant.id}: the copy's {mutant.file} differs from its manifest before mutation")
    return original


def run_mutant(worker: Worker, mutant: Mutant) -> dict[str, Any]:
    """Rules 4-6 for one mutant. The copy is restored and verified (hash and whole tree) whatever happens; a mutant
    whose runs the campaign's stop interrupted gets no outcome (execution 'interrupted')."""
    where = worker.campaign.evidence / "mutants" / mutant.id
    result: dict[str, Any] = {**mutant.record(), "outcome": None, "execution": "executed",
                              "infrastructure_class": None, "classes": [], "failing_tests": [], "runs": []}
    if not worker.pristine.get(mutant.file, "").startswith("f:"):
        return {**result, "outcome": "INVALID", "detail": "not applicable: not a regular file of the copied tree"}
    original = _original(worker, mutant)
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
    interrupted = None
    try:
        written = _copy_file(worker, mutant.file, mutated)
        if written != mutated or mutant.replacement.encode() not in written:
            result.update(outcome="INVALID", detail="the mutation was not applied as intended")
        else:
            verdict = _mutated_runs(worker, mutant, expected, where, result)
    except Aborted as exc:
        interrupted = str(exc)
    except ContainmentError as exc:
        raise IntegrityError(f"{mutant.id}: the copy's {mutant.file} cannot be written safely: {exc}") from exc
    finally:
        result["restoration"] = _restore(worker, mutant, original, expected)
    restored = None
    if interrupted is None and verdict is not None and verdict.outcome == "KILL-CANDIDATE":
        try:
            restored = _restored_run(worker, mutant, verdict, where, result)
        except Aborted as exc:
            interrupted = str(exc)
    if interrupted is not None:
        return {**result, "outcome": None, "execution": "interrupted",
                "detail": f"not judged: {interrupted} (the campaign stopped at an earlier failure)"}
    if verdict is not None:
        outcome, infra_class, detail = classify(verdict, restored)
        result.update(outcome=outcome, infrastructure_class=infra_class, detail=detail,
                      classes=list(verdict.classes) or ([] if restored is None else list(restored.classes)),
                      failing_tests=list(verdict.failing) if outcome == "KILLED" else [])
    return result


def _restored_run(worker: Worker, mutant: Mutant, candidate: Verdict, where: Path,
                  result: dict[str, Any]) -> Verdict:
    """A kill candidate's tests on the restored copy: every test, the failing ones included, must pass again."""
    rerun = worker.execute("tests-restored", worker.pytest_argv(mutant.selection), worker.pristine,
                           where / "4-restored-tests")
    restored = judge(rerun, worker.campaign.expected[mutant.selection])
    if restored.outcome == "SURVIVED" and not set(candidate.failing) <= {
            t for t, o in rerun.report["outcomes"].items() if o == "passed"}:
        restored = Verdict("INCONCLUSIVE", "the failing tests did not pass again")
    result["runs"].append(_run_summary(rerun, restored))
    return restored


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
    unstable = result["unstable_failures"] = sorted(set(first.failing) ^ set(again.failing))
    return Verdict("KILL-CANDIDATE", f"{len(stable)} tests failed in both runs with the mutant (first run "
                                     f"{len(first.failing)}, second run {len(again.failing)}, in one run only "
                                     f"{len(unstable)})", failing=stable)


def _restore(worker: Worker, mutant: Mutant, original: bytes, mutated: dict[str, str]) -> str:
    """Rule 6, R2 and R5: the original is written back (read/write_beneath; verified by hash and whole copy) only into
    the exactly mutated copy, any other state is rebuilt from the original repository, and an unverifiable restoration
    stops the campaign. An untouchable copy (quarantined, or its sandbox unconfirmed) is not even inspected."""
    if worker.sandbox.untouchable():
        return "quarantined"
    state = worker.copy_state()
    if state == worker.pristine:
        return "verified"          # the mutation was never written, or the copy was rebuilt after a changed run
    if state == mutated:
        try:
            if _copy_file(worker, mutant.file, original) == original and worker.copy_state() == worker.pristine:
                return "restored"
        except ContainmentError:
            pass
    worker.build()
    if worker.copy_state() != worker.pristine:
        raise IntegrityError(f"{mutant.id}: the copy could not be restored")
    return "rebuilt"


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
            "af_unix": run.af_unix, "filesystem_changes": run.changes[:50], "containment": run.containment,
            "aborted": run.aborted,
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
        self.workers: list[Worker] = []
        self.scheduled: list[Mutant] = []
        self.first_failure: dict[str, Any] | None = None
        self.record: dict[str, Any] = {"schema": RESULTS_SCHEMA}
        self.timing: dict[str, Any] = {"started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "runs": {}}
        self.plan = Plan(**self.setup.plan_parts, protected=self.setup.protected,
                         support=self.setup.scratch / "s", socket_reserve=config.socket_reserve,
                         host_ns=host_namespaces(), weaken=frozenset(config.weaken))

    def keep(self, where: Path, run: RunRecord, files: dict[str, bytes]) -> None:
        """Rule 8: a run's command, output, launcher status, confirmation, reports (*files*: the bytes the harness
        read safely, never a path into the scratch) and file system changes."""
        where.mkdir(parents=True, exist_ok=True)
        write_json(where / "command.json", {"kind": run.kind, "argv": display_argv(run.argv),
                                            "environment": run.env, "sandbox": run.sandbox_argv})
        (where / "stdout.txt").write_bytes(run.stdout)
        (where / "stderr.txt").write_bytes(run.stderr)
        write_json(where / "launch.json", {"exit": run.returncode, "timed_out": run.timed_out,
                                           "launcher_status": run.launcher, "confirmation": run.confirmation,
                                           "isolation_problems": run.problems, "seconds": run.seconds,
                                           "aborted": run.aborted, "terminated": run.reaped,
                                           "termination": run.termination,
                                           "containment": run.containment, "filesystem_changes": run.changes})
        for name, data in files.items():
            (where / {REPORT_FILE: "junit.xml"}.get(name, name)).write_bytes(data)
        with self.lock:
            self.timing["runs"][str(where.relative_to(self.evidence))] = run.seconds

    def fail(self, failure: dict[str, Any]) -> None:
        """R3: the first infrastructure, integrity or harness failure is kept, no further mutant or sandbox starts, and
        every running sandbox is killed (its run reported as interrupted, never judged). There is no retry."""
        with self.lock:
            if self.first_failure is None:
                self.first_failure = failure
        self.stop.set()
        self.registry.close()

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
        self.registry.close()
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
        self.workers = workers
        for worker in workers:
            worker.build()
        record["preflight"] = {}
        for worker in workers:      # R3: the first failed preflight stops; no further sandbox starts
            found = run_preflight(worker, self.evidence / "preflight" / f"w{worker.index}")
            write_json(self.evidence / "preflight" / f"w{worker.index}" / "preflight.json", found)
            record["preflight"][f"w{worker.index}"] = {
                "passed": found["passed"], "classes": {k: {"ok": v["ok"]} for k, v in found["classes"].items()},
                "nested_sandbox": {"available": found["nested_sandbox"]["available"]}}
            if not found["passed"]:
                self.fail({"phase": "preflight", "worker": worker.index, "kind": "isolation",
                           "detail": "failed classes: " + ", ".join(k for k, v in found["classes"].items()
                                                                     if not v["ok"]),
                           "evidence": f"preflight/w{worker.index}"})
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
                "exclusions": [e.record("test") for e in inventory.exclusions],
                "unsupported_suites": [e.record("suite") for e in inventory.unsupported_suites],
                "coverage_reductions": [e.record("test") for e in inventory.coverage_reductions],
                "duplicates": inventory.duplicates(), "suites_referencing_bubblewrap": static,
                "selected": [m.id for m in selected], "text": inventory.text}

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
        if run.returncode != 0 or run_signals(run):
            raise HarnessError(f"the pytest version probe failed in the sandbox (exit {run.returncode}, "
                               f"{run_signals(run)}): nothing is run")
        return run.stdout.decode(errors="replace").strip()

    def _campaign(self, workers: list[Worker]) -> int:
        record, inventory = self.record, self.inventory
        assert inventory is not None
        selected = self._selected()
        unsupported = {entry.subject for entry in inventory.unsupported_suites}
        runnable = [m for m in selected if m.active and not unsupported & set(m.suites)]
        selections = {f"S{n + 1}": s for n, s in enumerate(sorted({m.selection for m in runnable}))}
        record["selections"] = {name: list(s) for name, s in selections.items()}
        record["commands"] = {name: workers[0].pytest_argv(s) for name, s in selections.items()}
        record["collect_commands"] = {name: display_argv(workers[0].collect_argv(s)) for name, s in selections.items()}
        self._check_exclusions(workers[0], selections)
        modules = sorted({m.file for m in runnable})
        if not self._baselines("baseline-before", workers, selections, modules):
            record["aborted"] = "the unmutated baseline failed: no mutant was applied"
            return EXIT_BASELINE
        self.results.update({m.id: {**m.record(), "outcome": None, "execution": "not-run (inactive)"}
                             for m in selected if not m.active})
        for mutant in selected:
            if mutant.active and unsupported & set(mutant.suites):
                self.results[mutant.id] = {**mutant.record(), "outcome": "INCONCLUSIVE", "infrastructure_class": None,
                                           "execution": "not-run (unsupported suite)",
                                           "detail": "a suite cannot run under full isolation (unsupported_suites); "
                                                     "not run", "runs": []}
        self._run_workers(workers, runnable)
        record["copies_restored"] = self._verify_copies()
        if self.first_failure is not None:
            failure = self.first_failure
            record["aborted"] = (f"stopped at the first failure: {failure['kind']} in {failure.get('mutant')} "
                                 f"(worker {failure.get('worker')}); no further mutant was started")
            return EXIT_FAILED if failure["kind"] in ("integrity", "harness-exception") else EXIT_UNRESOLVED
        self._baselines("baseline-after", workers, selections, [])
        return EXIT_OK

    def _baselines(self, label: str, workers: list[Worker], selections: dict[str, tuple[str, ...]],
                   modules: list[str]) -> bool:
        """Every worker's baseline; the first failed check stops the campaign (R3)."""
        results = self.record.setdefault(label.replace("-", "_"), [])
        for worker in workers:
            found = worker.baseline(label, selections, modules)
            results += found
            failed = [r for r in found if not r["ok"]]
            if failed:
                self.fail({"phase": label, "worker": worker.index, "kind": "baseline", "detail": failed[0]["detail"],
                           "evidence": f"{label}/w{worker.index}"})
                return False
        return bool(results)

    def _check_exclusions(self, worker: Worker, selections: dict[str, tuple[str, ...]]) -> None:
        """D6: every excluded test must exist (an exclusion never silently drops more than it names): it must be the
        node id of a test the selections collect without the exclusions."""
        inventory = self.inventory
        assert inventory is not None
        if not inventory.exclusions:
            return
        suites = tuple(sorted({s for sel in selections.values() for s in sel}))
        run = worker.execute("collect", worker.collect_argv(suites, exclusions=False), worker.pristine,
                             self.evidence / "exclusions")
        collected = {nodeid for nodeid, _ in run.collected or []}
        missing = [entry.subject for entry in inventory.exclusions if entry.subject not in collected]
        if run.returncode != 0 or run_signals(run) or run.collected is None:
            raise HarnessError(f"the exclusion check's collection failed (exit {run.returncode}, {run_signals(run)}, "
                               f"{run.collection_problems})", EXIT_BASELINE)
        if missing:
            raise HarnessError(f"excluded tests that the selections do not collect: {missing}", EXIT_BASELINE)

    def _run_workers(self, workers: list[Worker], mutants: list[Mutant]) -> None:
        """The workers take mutants from one queue until it is empty or the campaign stops (R3, see fail); mutants never
        started are reported as not executed (_finish)."""
        work: queue.Queue[Mutant] = queue.Queue()
        for mutant in mutants:
            work.put(mutant)
        self.scheduled = list(mutants)

        def loop(worker: Worker) -> None:
            while not self.stop.is_set():
                try:
                    mutant = work.get_nowait()
                except queue.Empty:
                    return
                started, failure = time.monotonic(), None
                try:
                    result = run_mutant(worker, mutant)
                except IntegrityError as exc:
                    result = {**mutant.record(), "outcome": None, "execution": "interrupted",
                              "infrastructure_class": None, "detail": f"integrity failure: {exc}", "runs": []}
                    failure = {"kind": "integrity", "detail": str(exc)}
                except Exception as exc:  # pylint: disable=broad-exception-caught  # reported, then the stop
                    result = {**mutant.record(), "outcome": "INCONCLUSIVE", "execution": "executed",
                              "infrastructure_class": None, "runs": [],
                              "detail": f"harness exception: {type(exc).__name__}: {exc}"}
                    failure = {"kind": "harness-exception", "detail": result["detail"]}
                if result.get("outcome") == "INFRASTRUCTURE":
                    failure = {"kind": result["infrastructure_class"], "detail": result.get("detail", "")}
                with self.lock:
                    self.results[mutant.id] = result
                    self.timing.setdefault("mutants", {})[mutant.id] = {
                        "worker": worker.index, "seconds": round(time.monotonic() - started, 3)}
                if failure is not None:
                    self.fail({"phase": "mutants", "mutant": mutant.id, "worker": worker.index, **failure,
                               "evidence": f"mutants/{mutant.id}"})
                print(f"{mutant.id:24s} {result.get('outcome') or result['execution']:15s} "
                      f"{result.get('detail', '')[:150]}", flush=True)

        self.threads = [threading.Thread(target=loop, args=(w,), daemon=True) for w in workers]
        for thread in self.threads:
            thread.start()
        while any(t.is_alive() for t in self.threads):
            for thread in self.threads:
                thread.join(0.5)

    def _verify_copies(self) -> dict[str, bool]:
        """Every copy must equal its pristine state, also after a stop (else it is rebuilt and verified again), except
        while its thread runs or when it is untouchable (quarantined, or its sandbox unconfirmed: the registry decides,
        R5)."""
        restored = {}
        alive = {index for index, thread in enumerate(self.threads) if thread.is_alive()}
        for worker in self.workers:
            ok, blocked = False, self.registry.blocking(worker.dir.name)
            if blocked:
                worker.sandbox.quarantine(blocked)
            if worker.index not in alive and worker.pristine and not worker.sandbox.quarantined:
                ok = worker.copy_state() == worker.pristine
                if not ok:
                    self.record.setdefault("copies_rebuilt_at_end", []).append(f"w{worker.index}")
                    try:
                        worker.build()
                        ok = worker.copy_state() == worker.pristine
                    except (HarnessError, OSError):
                        ok = False
            restored[f"w{worker.index}"] = ok
        return restored

    def _finish(self, before: dict[str, Any], status: int) -> int:
        """Fingerprint the original repository again, write the results, and decide the exit status."""
        if "before-final-fingerprint" in self.setup.config.hooks:
            self.setup.config.hooks["before-final-fingerprint"](self.setup.repo)
        after = repo_fingerprint(self.setup.repo)
        write_json(self.evidence / "original-fingerprint-after.json", after)
        record = self.record
        record["original_repository"] = {"before": before["digest"], "after": after["digest"],
                                         "identical": before == after}
        for mutant in self.scheduled:
            self.results.setdefault(mutant.id, {**mutant.record(), "outcome": None, "execution": "not-executed",
                                                "infrastructure_class": None, "runs": [],
                                                "detail": "not executed: the campaign stopped before it started"})
        if self.workers:       # after all sandbox activity: a later quarantine overrides an earlier verification (R5.2)
            record["copies_restored"] = self._verify_copies()
        record["sandboxes"] = self.registry.summary()
        self._quarantine_record()
        if self.first_failure is not None:
            record["first_failure"] = self.first_failure
        if self.results:
            record["mutants"] = [self.results[key] for key in sorted(self.results)]
        mutants = record.get("mutants", [])
        record["not_executed"] = sorted(m["id"] for m in mutants if m.get("execution") == "not-executed")
        record["interrupted"] = sorted(m["id"] for m in mutants if m.get("execution") == "interrupted")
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
        record["unresolved"] = sorted(outcomes["INFRASTRUCTURE"] + outcomes["INCONCLUSIVE"])
        status = self._decide(status, outcomes)
        record["acceptable_as_evidence"] = (record.get("mode") == "run" and status in (EXIT_OK, EXIT_FINDINGS)
                                            and not record["partial"] and not record["not_executed"]
                                            and not record["interrupted"])
        record["dispositions_complete"] = record["acceptable_as_evidence"] and status == EXIT_OK
        record["exit_status"] = status
        write_json(self.evidence / "results.json", record)
        self.timing["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        write_json(self.evidence / "timing.json", self.timing)
        (self.evidence / "report.md").write_text(render_report(record), encoding="utf-8")
        return status

    def _decide(self, status: int, outcomes: dict[str, list[str]]) -> int:
        """The exit status: a completed run by its outcomes; any run fails (6) when a copy was not restored, a
        sandbox's termination is not confirmed, or the original repository changed."""
        record = self.record
        if status == EXIT_OK and record.get("mode") == "run":
            if not (record.get("baseline_after") and all(r["ok"] for r in record["baseline_after"])):
                record["aborted"] = "the final baseline failed"
                status = EXIT_FAILED
            elif record["unresolved"]:
                status = EXIT_UNRESOLVED
            elif (record["survivors"]["undispositioned"] or outcomes["INVALID"]
                  or record["equivalence_contradicted"] or record["partial"]):
                status = EXIT_FINDINGS
        if self.workers and not all(record.get("copies_restored", {"-": False}).values()):
            record["aborted"] = f"a copy was not restored: {record.get('copies_restored')}"
            status = EXIT_FAILED
        boxes = record["sandboxes"]
        if boxes["running"] or boxes["unconfirmed"] or boxes["confirmed_terminated"] != boxes["launched"]:
            record["aborted"] = f"sandbox processes are not confirmed terminated: {boxes}"
            status = EXIT_FAILED
        for key, entry in record.get("quarantined", {}).items():
            record["aborted"] = f"sandbox termination not established, {key} quarantined: {entry['reason']}"
            status = EXIT_FAILED
        if not record["original_repository"]["identical"]:
            record["aborted"] = "the original repository changed during the campaign"
            status = EXIT_FAILED
        return status

    def _quarantine_record(self) -> None:
        """R5: quarantined scratch directories with their reasons in the results and in QUARANTINE.md (in the evidence,
        never the scratch directory); the operator's procedure: mutation-testing.md, "Quarantine"."""
        quarantined = {f"w{w.index}": {"scratch": str(w.dir), "reason": w.sandbox.quarantined}
                       for w in self.workers if w.sandbox.quarantined}
        if quarantined:
            self.record.update(quarantined=quarantined, operator_action_required="see QUARANTINE.md")
            lines = ["# Operator action required: sandbox termination not established\n\nNot inspected, restored, "
                     "rebuilt or removed by the harness; the copies are NOT restored. Establish that no process uses a "
                     "directory before removing it (mutation-testing.md, Quarantine).\n",
                     *(f"- {key}: `{entry['scratch']}`: {entry['reason']}" for key, entry in quarantined.items())]
            (self.evidence / "QUARANTINE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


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
    for key in ("refused", "aborted", "operator_action_required"):
        if key in record:
            lines.append(f"- **{key}**: {record[key]}")
    if "first_failure" in record:
        lines.append(f"- **first failure**: {json.dumps(record['first_failure'], sort_keys=True)[:400]}")
    for key in ("not_executed", "interrupted"):
        if record.get(key):
            lines.append(f"- {key.replace('_', ' ')} (no outcome): {', '.join(record[key])}")
    if "sandboxes" in record:
        lines.append(f"- sandboxes: {record['sandboxes']['launched']} launched, "
                     f"{record['sandboxes']['confirmed_terminated']} confirmed terminated")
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
        flaky = [f"{m['id']} ({len(m['unstable_failures'])})" for m in record["mutants"] if m.get("unstable_failures")]
        lines += ["", "## Mutants", "", f"With tests that failed in one run only: {', '.join(flaky) or 'none'}", "",
                  "| id | outcome | class | detail |", "|---|---|---|---|"]
        lines += [f"| {m['id']} | {m.get('outcome') or m.get('execution') or m['status']} | "
                  f"{m.get('infrastructure_class') or ''} | "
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


def junit_identity(nodeid: str) -> str:
    """The test identity pytest's JUnit report gives the node id *nodeid* (pytest 9's mangle_test_address); used only to
    match declared exclusions and coverage reductions (a mismatch can only refuse)."""
    path, sep, tail = nodeid.partition("::")
    names = [re.sub(r"\.py$", "", path.replace("/", "."))]
    if sep:
        name_part, bracket, params = tail.partition("[")
        names += name_part.split("::")
        names[-1] += bracket + params
    name = re.sub("[^\t\n\r\x20-\x7e\x80-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]",   # pytest's bin_xml_escape
                  lambda m: f"#x{ord(m.group()):02X}" if ord(m.group()) <= 0xFF else f"#x{ord(m.group()):04X}",
                  names[-1])
    return ".".join(names[:-1]) + "::" + name


def covers(subject: str, test: str) -> bool:
    """Whether a declared node id, test file or directory (an exclusion or a coverage reduction) covers the test
    identity *test*."""
    if "::" in subject:
        return junit_identity(subject) == test
    classname, dotted = test.split("::", 1)[0], re.sub(r"\.py$", "", subject.rstrip("/").replace("/", "."))
    return classname == dotted or classname.startswith(dotted + ".")


def mutation_edit(target: str, replacement: str) -> list[list[str]]:
    """What a mutant changes, without its context: the differing segments of target and replacement."""
    matcher = difflib.SequenceMatcher(None, target, replacement, autojunk=False)
    return [[tag, target[i1:i2], replacement[j1:j2]] for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal"]


def change_kind(was: dict[str, Any], now: dict[str, Any]) -> str | None:
    """How an active mutant's definition changed: None, 'moved' (another file or indentation only), 'retargeted'
    (another target, the same edit) or 'changed' (another edit: changed mutation semantics)."""
    def dedent(text: str) -> str:
        return "\n".join(line.strip() for line in text.splitlines())
    if all(was[key] == now[key] for key in ("file", "target", "replacement")):
        return None
    if (dedent(was["target"]), dedent(was["replacement"])) == (dedent(now["target"]), dedent(now["replacement"])):
        return "moved"
    if mutation_edit(was["target"], was["replacement"]) == mutation_edit(now["target"], now["replacement"]):
        return "retargeted"
    return "changed"


def _results_problems(name: str, result: dict[str, Any],
                      raw: bytes | None) -> tuple[list[str], Inventory | None, dict[str, dict[str, Any]]]:
    """A campaign's results as a basis for a comparison: acceptable evidence, unique well-formed ids, definitions equal
    to the inventory they name (by hash), and outcomes, kill set and counts that agree."""
    if result.get("schema") != RESULTS_SCHEMA:
        return [f"the {name} file is not a {RESULTS_SCHEMA} result"], None, {}
    problems = []
    if any((result.get("mode") != "run", result.get("acceptable_as_evidence") is not True, result.get("partial"),
            result.get("exit_status") not in (EXIT_OK, EXIT_FINDINGS), result.get("not_executed"),
            result.get("interrupted"))):
        problems.append(f"the {name} campaign is not acceptable evidence (exit {result.get('exit_status')}, "
                        f"partial {result.get('partial')})")
    entries = result.get("mutants")
    if not isinstance(entries, list) or not all(isinstance(m, dict) and isinstance(m.get("id"), str)
                                                for m in entries):
        return problems + [f"the {name} results have no well-formed mutant list"], None, {}
    ids = [m["id"] for m in entries]
    if len(set(ids)) != len(ids):
        problems.append(f"the {name} results list mutant ids more than once: "
                        f"{sorted({i for i in ids if ids.count(i) > 1})}")
    malformed = sorted(m["id"] for m in entries if m.get("status") not in ("active", "superseded", "retired")
                       or not all(isinstance(m.get(key), str) for key in ("file", "target", "replacement"))
                       or not isinstance(m.get("suites"), list) or not all(isinstance(s, str) for s in m["suites"]))
    if malformed:
        problems.append(f"the {name} results have malformed mutant entries: {malformed}")
    entries = [m for m in entries if m["id"] not in malformed]
    mutants = {m["id"]: m for m in entries}
    found, inventory = _results_inventory(name, result, raw, mutants)
    problems += found
    for mutant in entries:
        active, outcome = mutant.get("status") == "active", mutant.get("outcome")
        if (outcome not in OUTCOMES) if active else (outcome is not None):
            problems.append(f"the {name} results give {mutant['id']} the outcome {outcome!r} "
                            f"(status {mutant.get('status')!r})")
        if outcome == "KILLED" and not mutant.get("failing_tests"):
            problems.append(f"the {name} results record {mutant['id']} as KILLED without failing tests")
    killed = sorted(m["id"] for m in entries if m.get("outcome") == "KILLED")
    counts = {outcome: sum(1 for m in entries if m.get("outcome") == outcome) for outcome in OUTCOMES}
    if result.get("kill_set") != killed or result.get("counts") != counts:
        problems.append(f"the {name} kill set or counts contradict the mutants' outcomes")
    return problems, inventory, mutants


def _results_inventory(name: str, result: dict[str, Any], raw: bytes | None,
                       mutants: dict[str, dict[str, Any]]) -> tuple[list[str], Inventory | None]:
    """The inventory the results name (embedded, or *raw*), verified by its hash; the results must list exactly its
    mutants, each with the inventory's definition."""
    meta = result.get("inventory") if isinstance(result.get("inventory"), dict) else {}
    text = meta.get("text")
    raw = text.encode("utf-8") if isinstance(text, str) else raw
    if raw is None:
        return [f"the {name} results carry no inventory (and no inventory.json lies next to them)"], None
    if sha256(raw) != meta.get("sha256"):
        return [f"the {name} inventory does not match the hash its results record"], None
    try:
        inventory = parse_inventory(raw, f"the {name} inventory")
    except HarnessError as exc:
        return [str(exc)], None
    defined = {m.id: m.record() for m in inventory.mutants}
    problems = []
    if set(defined) != set(mutants) or meta.get("selected") != sorted(defined):
        problems.append(f"the {name} results do not list exactly their inventory's mutants: "
                        f"{sorted(set(defined) ^ set(mutants))}")
    problems += [f"the {name} results' definition of {mid} differs from its inventory's"
                 for mid in sorted(set(defined) & set(mutants))
                 if {key: mutants[mid].get(key) for key in defined[mid]} != defined[mid]]
    return problems, inventory


def _selection_tests(name: str, result: dict[str, Any]) -> tuple[dict[tuple[str, ...], frozenset[str]], list[str]]:
    """The executed test identities of each selection of a campaign (its baselines; every worker must agree)."""
    tests, problems = {}, []
    selections = result.get("selections") if isinstance(result.get("selections"), dict) else {}
    for label, suites in sorted(selections.items()):
        lists = [tuple(r.get("tests") or ()) for r in result.get("baseline_before") or []
                 if isinstance(r, dict) and r.get("selection") == label]
        if not lists or len(set(lists)) != 1 or len(set(lists[0])) != len(lists[0]) or not lists[0]:
            problems.append(f"the {name} baselines of {label} do not give one set of unique test identities")
        else:
            tests[tuple(sorted(set(suites)))] = frozenset(lists[0])
    return tests, problems


def _approved(subject: str, entries: list[Entry], removed_suite: bool = False) -> Entry | None:
    """The first declaration covering a lost test identity (or, with *removed_suite*, a removed suite path)."""
    for entry in entries:
        if removed_suite and (entry.subject == subject or subject.startswith(entry.subject.rstrip("/") + "/")):
            return entry
        if not removed_suite and covers(entry.subject, subject):
            return entry
    return None


def compare(before: dict[str, Any], after: dict[str, Any],
            inventories: tuple[bytes | None, bytes | None] = (None, None)) -> dict[str, Any]:
    """R1 (review) and R6/MC3, as specified in mutation-testing.md ("Comparison"): both results verified against their
    inventories (embedded or *inventories*, by hash); strictly equivalent inventories; preserved coverage; kill set
    after ⊇ before."""
    problems: list[str] = []
    old = _Side.of("before", before, inventories[0], problems)
    new = _Side.of("after", after, inventories[1], problems)
    report: dict[str, Any] = {
        "schema": COMPARISON_SCHEMA, "problems": problems, "missing": sorted(set(old.mutants) - set(new.mutants)),
        "added": sorted(set(new.mutants) - set(old.mutants)), "retargeted": [], "unexplained_changes": [],
        "unapproved_mutation_changes": [], "status_changes": [], "suites_added": [], "suites_removed": [],
        "tests_added": [], "tests_lost": [], "unapproved_coverage_reductions": []}
    declared = _selection_changes(old.inventory, new.inventory, report)
    for mutant_id in sorted(set(old.mutants) & set(new.mutants)):
        _compare_mutant(old.mutants[mutant_id], new.mutants[mutant_id], (old.tests, new.tests), declared, report)
    lost, accounted = _kill_set_changes(old.mutants, new.mutants)
    report.update(kill_set_before=sorted(m for m, v in old.mutants.items() if v.get("outcome") == "KILLED"),
                  kill_set_after=sorted(m for m, v in new.mutants.items() if v.get("outcome") == "KILLED"),
                  lost_kills=lost, accounted_by_supersession_or_retirement=accounted,
                  inventories_equivalent=not (report["missing"] or report["added"] or report["unexplained_changes"]
                                              or report["unapproved_mutation_changes"]),
                  coverage_preserved=not (report["unapproved_coverage_reductions"]
                                          or report["unapproved_exclusions"]),
                  kill_set_preserved=not lost)
    report["passed"] = (not problems and report["inventories_equivalent"] and report["coverage_preserved"]
                        and report["kill_set_preserved"])
    return report


@dataclasses.dataclass(frozen=True)
class _Side:
    """One campaign of a comparison: its verified inventory, its mutants by id, and its selections' test identities."""

    inventory: Inventory | None
    mutants: dict[str, dict[str, Any]]
    tests: dict[tuple[str, ...], frozenset[str]]

    @classmethod
    def of(cls, name: str, result: dict[str, Any], raw: bytes | None, problems: list[str]) -> _Side:
        """Verify one campaign's results (problems are appended)."""
        found, inventory, mutants = _results_problems(name, result, raw)
        tests, more = _selection_tests(name, result)
        problems += found + more
        return cls(inventory, mutants, tests)


def _selection_changes(before: Inventory | None, after: Inventory | None, report: dict[str, Any]) -> list[Entry]:
    """Added and removed exclusions and unsupported suites; returns the declarations that approve a lost test (the
    coverage reductions and the approved new exclusions)."""
    exclusions_before = {e.subject: e for e in (before.exclusions if before else ())}
    exclusions_after = {e.subject: e for e in (after.exclusions if after else ())}
    added = [exclusions_after[s] for s in sorted(set(exclusions_after) - set(exclusions_before))]
    report.update(exclusions_added=[e.record("test") for e in added],
                  exclusions_removed=sorted(set(exclusions_before) - set(exclusions_after)),
                  unapproved_exclusions=[e.subject for e in added if not e.approval],
                  unsupported_suites_changed=sorted({e.subject for e in (before.unsupported_suites if before else ())}
                                                    ^ {e.subject for e in (after.unsupported_suites if after else ())}))
    return [*(after.coverage_reductions if after else ()), *(e for e in added if e.approval)]


def _kill_set_changes(old: dict[str, dict[str, Any]],
                      new: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """R6: the lost kills, and the kills accounted for by supersession (by a KILLED mutant) or approved retirement."""
    lost, accounted = [], []
    for mutant_id in sorted(m for m, v in old.items() if v.get("outcome") == "KILLED"):
        now = new.get(mutant_id)
        if now is None:
            lost.append({"id": mutant_id, "after": "missing"})
        elif now.get("status") == "superseded":
            by = new.get(now.get("superseded_by"), {})
            entry = {"id": mutant_id, "after": f"superseded by {now.get('superseded_by')} ({by.get('outcome')})"}
            (accounted if by.get("outcome") == "KILLED" else lost).append(entry)
        elif now.get("status") == "retired":
            accounted.append({"id": mutant_id, "after": f"retired: {now.get('reason')} "
                                                        f"(approval: {now.get('approval')})"})
        elif now.get("outcome") != "KILLED":
            lost.append({"id": mutant_id, "after": now.get("outcome")})
    return lost, accounted


def _compare_mutant(was: dict[str, Any], now: dict[str, Any],
                    tests: tuple[dict[tuple[str, ...], frozenset[str]], dict[tuple[str, ...], frozenset[str]]],
                    declared: list[Entry], report: dict[str, Any]) -> None:
    """One mutant id present before and after: its status, its definition and its coverage (see compare)."""
    mutant_id = was["id"]
    status_keys = ("status", "superseded_by", "reason", "approval")
    if any(was.get(key) != now.get(key) for key in status_keys):
        report["status_changes"].append({"id": mutant_id, "before": {k: was.get(k) for k in status_keys},
                                         "after": {k: now.get(k) for k in status_keys}})
    if was.get("status") != "active" or now.get("status") != "active":
        return
    kind = change_kind(was, now)
    if kind is not None:
        retargets = now.get("retargets") or {}
        entry = {"id": mutant_id, "kind": kind, "reason": retargets.get("reason"),
                 "approval": retargets.get("approval"),
                 "before": {key: was[key] for key in ("file", "target", "replacement")},
                 "after": {key: now[key] for key in ("file", "target", "replacement")}}
        if retargets.get("from") != entry["before"]:
            report["unexplained_changes"].append(entry)
        elif kind == "changed" and not retargets.get("approval"):
            report["unapproved_mutation_changes"].append(entry)
        else:
            report["retargeted"].append(entry)
    _compare_coverage(was, now, tests, declared, report)


def _compare_coverage(was: dict[str, Any], now: dict[str, Any],
                      tests: tuple[dict[tuple[str, ...], frozenset[str]], dict[tuple[str, ...], frozenset[str]]],
                      declared: list[Entry], report: dict[str, Any]) -> None:
    """A mutant's suites and executed test identities before and after: additions are reported, every removal needs
    a declaration (a coverage reduction or an approved new exclusion)."""
    mutant_id = was["id"]
    suites_before, suites_after = set(was.get("suites") or ()), set(now.get("suites") or ())
    if suites_after - suites_before:
        report["suites_added"].append({"id": mutant_id, "suites": sorted(suites_after - suites_before)})
    for suite in sorted(suites_before - suites_after):
        approval = _approved(suite, declared, removed_suite=True)
        report["suites_removed"].append({"id": mutant_id, "suite": suite,
                                         "approved_by": approval.record("test") if approval else None})
        if approval is None:
            report["unapproved_coverage_reductions"].append({"id": mutant_id, "suite": suite})
    executed_before = tests[0].get(tuple(sorted(suites_before)))
    executed_after = tests[1].get(tuple(sorted(suites_after)))
    if executed_before is None or executed_after is None:
        report["problems"].append(f"{mutant_id}: no baseline test identities for its selection")
        return
    if executed_after - executed_before:
        report["tests_added"].append({"id": mutant_id, "count": len(executed_after - executed_before),
                                      "tests": sorted(executed_after - executed_before)[:50]})
    lost = sorted(executed_before - executed_after)
    unapproved = [test for test in lost if _approved(test, declared) is None]
    if lost:
        report["tests_lost"].append({"id": mutant_id, "count": len(lost), "tests": lost[:50],
                                     "unapproved_count": len(unapproved)})
    if unapproved:
        report["unapproved_coverage_reductions"].append({"id": mutant_id, "tests": unapproved[:50],
                                                         "count": len(unapproved)})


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
            results, inventories = [], []
            for option, value in (("--before", args.before), ("--after", args.after)):
                path = absolute(value, option)
                try:
                    results.append(json.loads(path.read_text(encoding="utf-8")))
                    sibling = path.parent / "inventory.json"     # the campaign's copy (results before the embedding)
                    inventories.append(sibling.read_bytes() if sibling.is_file() else None)
                except (OSError, ValueError) as exc:
                    raise HarnessError(f"unreadable results: {exc}", EXIT_USAGE) from exc
            out = absolute(args.out, "--out")
            if out.exists():
                raise HarnessError(f"{out} exists (evidence is never overwritten)")
            report = compare(results[0], results[1], (inventories[0], inventories[1]))
            write_json(out, report)
            print(json.dumps({k: report[k] for k in ("passed", "inventories_equivalent", "coverage_preserved",
                                                      "kill_set_preserved", "missing", "added", "lost_kills",
                                                      "problems")}, sort_keys=True))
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
