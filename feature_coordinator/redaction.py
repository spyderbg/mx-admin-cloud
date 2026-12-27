"""Text safety for everything the coordinator logs, prints or records: GitHub tokens and provider secrets
redacted, terminal control sequences removed, whitespace collapsed, length bounded.

`sanitize` (Phase 4) and `redact_secrets` (W4) with their regular expressions, moved verbatim from
`github_api.py` (F4, Issue #110). A standard-library-only leaf: it imports nothing from the package, so any
module can use it without depending on the GitHub adapter.

`credentials` (W4.7) is the opposite tool: it reports the credentials a file's content holds. Redaction may hide too
much, a finding must be right, so it knows only formats that identify themselves (no NAME=value assignments). Every
one of them (`CREDENTIAL_FORMATS`) is also redacted from the reviewer's prompt (review_context.clean).
"""

from __future__ import annotations

import re
from typing import Any

_TOKEN_RE = re.compile(r"(gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}"
                       r"|(?i:bearer|token)\s+[A-Za-z0-9_.\-]{12,})")
_CONTROL_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# Secrets an agent CLI might print (W4): provider API keys and OAuth tokens, and NAME=value /
# "name": value assignments of keys, tokens, secrets, passwords.
_SECRET_RE = re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_\-]{16,}|\bAIza[A-Za-z0-9_\-]{30,}")
_ASSIGNMENT_RE = re.compile(r"(?i)\b([A-Z0-9_]*(?:API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTHORIZATION|CREDENTIALS?)"
                            r"[\"']?\s*[:=]\s*[\"']?)(?!\[redacted\])(?:(?:bearer|basic|token)\s+)?[^\s\"',;}]{4,}")

# Credentials in a file's content: complete GitHub tokens, provider keys (`sk-…`; Google; AWS key IDs) and unencrypted
# private keys with all of their key material, up to the END line. Each is searched on its own, in linear time: an
# `sk-` run is matched once and judged afterwards (_is_key), not by looking ahead again from every `sk-` in it.
_TOKEN_FORMATS = (r"\bgh[pousr]_[A-Za-z0-9]{36,}|\bgithub_pat_[A-Za-z0-9_]{36,}"
                  r"|\bAIza[A-Za-z0-9_\-]{35}(?![A-Za-z0-9_\-])|\bAKIA[0-9A-Z]{16}\b")
_SK_FORMAT = r"\bsk-[A-Za-z0-9_\-]{20,}"
_PRIVATE_KEY_FORMAT = (r"-----BEGIN (?:[A-Z]{2,10} ){0,2}PRIVATE KEY-----(?:\\[rn]|\s)*[A-Za-z0-9+/=]{16}"
                       r"(?:[A-Za-z0-9+/=\s]+|\\[rn])*")
CREDENTIAL_FORMATS = f"{_TOKEN_FORMATS}|{_SK_FORMAT}|{_PRIVATE_KEY_FORMAT}"
_TOKEN_FORMATS_RE, _SK_RE, _PRIVATE_KEY_RE = (
    re.compile(text.encode("ascii")) for text in (_TOKEN_FORMATS, _SK_FORMAT, _PRIVATE_KEY_FORMAT))
_LINE_BREAKS_RE = re.compile(rb"\\[rn]|\s")


def _is_key(token: bytes) -> bool:
    """An `sk-…` token is a key only with a digit and a capital: `sk-some-long-css-class` is none."""
    return re.search(rb"[0-9]", token) is not None and re.search(rb"[A-Z]", token) is not None


def credentials(content: bytes) -> frozenset[bytes]:
    """The credentials *content* holds (to compare two versions of a file; never log, print or record them). A private
    key counts with its complete key material, without the line breaks: another layout of it is the same key."""
    return frozenset((*_TOKEN_FORMATS_RE.findall(content), *filter(_is_key, _SK_RE.findall(content)),
                      *(_LINE_BREAKS_RE.sub(b"", key) for key in _PRIVATE_KEY_RE.findall(content))))


def holds_private_key(content: bytes) -> bool:
    """Whether *content* holds one of the private keys `credentials` reports."""
    return _PRIVATE_KEY_RE.search(content) is not None


def redact_secrets(text: str) -> str:
    """Only the secrets above replaced by [redacted]; the text keeps its shape (W4: task reasons
    that quote an agent CLI's error output)."""
    return _ASSIGNMENT_RE.sub(r"\1[redacted]", _SECRET_RE.sub("[redacted]", text))


def sanitize(text: Any, limit: int = 300) -> str:
    """Make untrusted or diagnostic text safe to log or print: tokens redacted, terminal
    control sequences removed, whitespace collapsed, length bounded."""
    value = _TOKEN_RE.sub("[redacted]", str(text))
    value = _CONTROL_RE.sub("", value)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1] + "…"
