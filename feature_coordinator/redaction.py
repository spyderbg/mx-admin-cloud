"""Text safety for everything the coordinator logs, prints or records: GitHub tokens and provider secrets
redacted, terminal control sequences removed, whitespace collapsed, length bounded.

`sanitize` (Phase 4) and `redact_secrets` (W4) with their regular expressions, moved verbatim from
`github_api.py` (F4, Issue #110). A standard-library-only leaf: it imports nothing from the package, so any
module can use it without depending on the GitHub adapter.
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
