"""Project configuration: roles, write scopes, protected paths, providers and gates.

`default_config()` is the mx-admin-cloud configuration. The documented example docs_agents/coordination/
project-config.example.yaml must load into exactly the same object (a test enforces that): it can never drift.

Fixed v5 safety ceilings are validated, not configurable: one writer per role, one execution host, one shared checkout
per feature, one final PR per feature, one serialized Git mutation coordinator; a configuration relaxing them fails.

Path patterns are deliberately simple so that disjointness between roles is provable: owned/excluded paths are
either `<dir>/**` (a subtree) or an exact relative file path. Protected and approval-required lists may
additionally use `*` within one path segment and a leading `**/` (any depth, e.g. `**/.env`).

Phase 3 adds the runtime section (OS containment, timeouts, heartbeats, per-role command allowlists for Claude
Code), baseline-aware lint gates (D-19) and the list of gates that are unsafe to run against a real checkout (B-7).

Phase 4 adds the `github` section: the repository, the coordinator identity written into every Issue it owns,
the write scope (test features only during Phase 4), the operators whose Issue-comment commands are accepted,
and retry/rate-limit bounds. It holds no credentials: the adapter uses the existing `gh` login.

The Phase 4 extension adds `github.project`: the GitHub Projects (v2) board that shows the coordinator's
Issues (owner, number and GraphQL node ID, the projects that must never be written, the Status options and
the Agent / Feature ID / Blocked Reason fields); off by default, `default_config()` uses the mx-admin-cloud board.

W4.3.1 adds `github.intake` (intake.py): an Issue a command author approves with `/worker approve <role> <spec-sha256>`
becomes one feature with one task of that role, verified by its `role_gates`. W4.5 adds `github.planning`:
label-approved, multi-task execution plans (intake_plan.py). W4.3.3 adds `github.publish`
(publish.py): such a feature is integrated, its own branch pushed, ONE Draft PR opened to its base branch, and — after
a person merged it — completed, its Issue closed and its Project #2 card moved to Done; the Worker never merges. W4.6.1
adds `github.review`, the advisory AI review of that Draft PR; W4.8.1 `github.repair`, its autonomous repair after
REQUEST_CHANGES; W4.6.2 `github.revision`, an operator's revisions of it; W4.6.3 `github.merge`, its automatic merge
into `dev` under the operator's signed authorization (the only way the Worker ever merges). Each is off by default.

W2 (functional Worker): a role names its agent (`provider`), may override its model (`model`, validated per agent
kind; "default" = the CLI's own default) and can be disabled (`enabled: false`). `runtime.execution_backend`:
`native-cli` (the installed CLIs with their subscription logins, no OS sandbox; opt-in `runtime.native_hardening`
confines their agent tools, native_hardening.py) or `bwrap` (Phase 3 containment; W1 `broker`).
Role commands use `{python}` (python_env.py). Legacy `agent_network`/`credential_files`: no effect.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

from .errors import ConfigError, ProviderError
from .integration_config import GitHubIntegrationConfig, integration_from_mapping
from .native_hardening import NativeHardening, hardening_from_mapping, validate_hardening
from .providers import (
    CLAUDE_CODE,
    CODEX,
    IGNORED_PROFILE_KEYS,
    MODEL_DEFAULT,
    REMOTE_QWEN,
    OpenAICompatibleProfile,
    ProviderKind,
    ProviderProfile,
    check_effective_input,
    check_model,
    profile_from_mapping,
)

ROLES = ("backend", "cli", "frontend", "automation", "coordination")
FULL_PROJECT = "full-project"
MAX_WRITERS_PER_ROLE = 1
SCHEMA_VERSION = 1
PER_PAGE = 100  # items per page of every GitHub listing (fixed: not a configuration key)
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._*-]+$")


@dataclass(frozen=True)
class RoleConfig:  # pylint: disable=too-many-instance-attributes
    """One specialized role: its agent (provider), model, write scope and whether it runs."""

    name: str
    provider: str
    owned: tuple[str, ...]
    excluded: tuple[str, ...] = ()
    max_writers: int = MAX_WRITERS_PER_ROLE
    model: str = ""        # W2: "" = the provider's model; "default" = the CLI's own default; else validated
    enabled: bool = True   # W2: a disabled role's tasks are never run (the runner reports unavailable)


@dataclass(frozen=True)
class LintGate:
    """A baseline-aware Pylint gate (D-19): findings already present at the feature base are
    reported; findings the feature introduces block. Runs in `root` with `targets`."""

    root: str
    targets: tuple[str, ...]
    pythonpath: tuple[str, ...] = ()
    policy: str = "block-new"


LINT_POLICIES = ("block-new",)  # D-19: new findings always block; no "disabled" or "report-only"


@dataclass(frozen=True)
class RuntimeConfig:  # pylint: disable=too-many-instance-attributes
    """How real runners and gates execute (Phase 3; network isolation W1, D-21)."""

    containment: str = "bwrap"
    execution_backend: str = "native-cli"   # W2: native-cli | bwrap (never a silent fallback between them)
    python_interpreter: str = "auto"        # W2: auto (workspace .venv, then python3) or an absolute path
    agent_network: bool = False  # W1: no effect (accepted for W2-W4 configs; ignored_settings)
    gate_network: bool = False
    task_timeout_seconds: int = 3600
    heartbeat_interval_seconds: int = 10
    stale_heartbeat_seconds: int = 120
    terminate_grace_seconds: int = 10
    gate_timeout_seconds: int = 900
    claude_max_budget_usd: float = 5.0
    secret_patterns: tuple[str, ...] = ("**/.env", "**/.env.*")
    secret_exempt_suffixes: tuple[str, ...] = (".example", ".sample", ".template")
    role_commands: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    native_hardening: NativeHardening = field(default_factory=NativeHardening)  # W1 decision A (opt-in)


@dataclass(frozen=True)
class WorkerConfig:  # pylint: disable=too-many-instance-attributes
    """W4: the autonomous Worker service and the Worker's scheduling defaults (YAML `worker:`). Safe defaults: the
    service is OFF until `autonomous.enabled` is set; one agent at a time; bounded, category-specific retries (#102:
    task_budget.py); validation auto-fix OFF; a conflict always stops its task (`recovery.stop_on_conflict`: fixed)."""

    autonomous_enabled: bool = False          # the service refuses to start unless explicitly enabled
    max_parallel: int = 1                     # agents at a time: the service (fixed 1 in W4) and `work`'s default
    idle_poll_seconds: int = 30               # how often an idle or waiting service looks again
    heartbeat_seconds: int = 30               # how often the service refreshes its health record
    max_launches_per_task: int = 10           # ordinary launches per task (Issue #102: a verified limit is exempt)
    retry_enabled: bool = True
    transient_max_attempts: int = 3           # retries after transient failures (network, CLI briefly missing)
    transient_initial_delay_seconds: int = 60
    transient_max_delay_seconds: int = 1800   # exponential backoff: initial · 2^(n-1), capped here
    subscription_enabled: bool = True         # wait for an exhausted subscription (never another billing method)
    subscription_recheck_interval_seconds: int = 900
    subscription_max_rechecks: int = 36       # Issue #102: 36 x 900 s = 9 h without a reliable reset time
    subscription_max_wait_seconds: int = 604800  # Issue #102: the recovery window from the first notice (3600..691200)
    subscription_shared: bool = False         # Issue #104: shared availability (subscription_scope.activation_problem)
    validation_auto_fix_enabled: bool = False  # OFF by default: redo the last step of a multi-step task
    validation_max_attempts: int = 2
    auto_recover_safe: bool = True            # W3 safe recovery (stale claims, settled checkpoints) at service start
    stop_orphans_after_deadline: bool = True  # stop an identified orphaned agent only after its run deadline
    startup_failure_limit: int = 3            # identical consecutive startup failures before "do not restart"


# worker: YAML path → WorkerConfig field (the mapping is parsed strictly; unknown keys are refused).
WORKER_KEYS: Mapping[tuple[str, ...], str] = {
    ("autonomous", "enabled"): "autonomous_enabled",
    ("max_parallel",): "max_parallel", ("idle_poll_seconds",): "idle_poll_seconds",
    ("heartbeat_seconds",): "heartbeat_seconds", ("max_launches_per_task",): "max_launches_per_task",
    ("retry", "enabled"): "retry_enabled", ("retry", "transient", "max_attempts"): "transient_max_attempts",
    ("retry", "transient", "initial_delay_seconds"): "transient_initial_delay_seconds",
    ("retry", "transient", "max_delay_seconds"): "transient_max_delay_seconds",
    ("retry", "subscription", "enabled"): "subscription_enabled",
    ("retry", "subscription", "shared"): "subscription_shared",
    ("retry", "subscription", "recheck_interval_seconds"): "subscription_recheck_interval_seconds",
    ("retry", "subscription", "max_rechecks"): "subscription_max_rechecks",
    ("retry", "subscription", "max_wait_seconds"): "subscription_max_wait_seconds",
    ("retry", "validation", "auto_fix_enabled"): "validation_auto_fix_enabled",
    ("retry", "validation", "max_attempts"): "validation_max_attempts",
    ("recovery", "auto_recover_safe"): "auto_recover_safe",
    ("recovery", "stop_orphans_after_deadline"): "stop_orphans_after_deadline",
    ("startup", "failure_limit"): "startup_failure_limit",
}
WORKER_FIXED: Mapping[tuple[str, ...], Any] = {("recovery", "stop_on_conflict"): True}


CONTAINMENT_MODES = ("bwrap",)  # gates and the bwrap backend are never unconfined
# W2: how real runners execute. `native-cli` runs the installed CLIs directly with the operator's
# subscription logins and is NOT a security sandbox; `bwrap` is the Phase 3 OS containment.
EXECUTION_BACKENDS = ("native-cli", "bwrap")
PYTHON_PLACEHOLDER = "{python}"


GITHUB_TRANSPORTS = ("gh-cli",)
# Phase 4 ceiling: only features marked `test` may be written to GitHub. Widening the scope to
# real features is an operator decision (Phase 5).
GITHUB_WRITE_SCOPES = ("test-features-only", "all-features")
COMMAND_PERMISSIONS = ("admin", "maintain", "write")
_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_COORDINATOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
PROJECT_OWNER_TYPES = ("user", "organization")
# The coordinator's board columns, in board order. Each key has a fixed meaning (project_sync.py);
# the configuration chooses only the option names.
STATUS_KEYS = ("backlog", "ready", "in_progress", "blocked", "review", "done")
DEFAULT_STATUS_NAMES = {"backlog": "Backlog", "ready": "Ready", "in_progress": "In Progress", "blocked": "Blocked",
                        "review": "Review", "done": "Done"}
# GitHub creates every new project with the Status options Todo / In Progress / Done. "Todo" is
# reused as Backlog (renamed, option ID kept), so items and workflows that point at it keep working.
DEFAULT_STATUS_REUSE = {"Todo": "backlog"}
DEFAULT_AGENT_NAMES = {"coordination": "Coordination", "backend": "Backend", "cli": "CLI", "frontend": "Frontend",
                       "automation": "Automation", "full-project": "Full Project"}
_PROJECT_NODE_RE = re.compile(r"^PVT_[A-Za-z0-9_-]{4,64}$")
_PROJECT_NAME_RE = re.compile(r"^[^\x00-\x1f\x7f\"\\]{1,50}$")
_BUILTIN_PROJECT_FIELDS = ("Title", "Assignees", "Labels", "Linked pull requests", "Milestone", "Repository",
                           "Reviewers", "Parent issue", "Sub-issues progress", "Type", "Tracks", "Tracked by")


@dataclass(frozen=True)
class GitHubProjectConfig:  # pylint: disable=too-many-instance-attributes
    """The GitHub Projects (v2) board that visualizes coordinator Issues (Phase 4 extension).

    The project is identified by owner, number AND node ID (all three must match before anything is written);
    `protected_numbers` are projects of the same owner that are never written (mx-admin-cloud: Project #1, the
    independent mxissues workflow's). The board projects the local state; it never claims, locks or approves."""

    enabled: bool = False
    owner: str = ""
    owner_type: str = "user"
    number: int = 0
    node_id: str = ""
    title: str = ""                       # informational; a mismatch is reported, identity is the node ID
    protected_numbers: tuple[int, ...] = ()
    status_field: str = "Status"
    status_names: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_STATUS_NAMES))
    status_reuse: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_STATUS_REUSE))
    agent_field: str = "Agent"
    agent_names: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_AGENT_NAMES))
    feature_id_field: str = "Feature ID"
    blocked_reason_field: str = "Blocked Reason"
    board_view: str = "Kanban"
    active_view: str = "Active Tasks"
    item_settle_seconds: float = 2.0      # after adding an item, before setting its fields (project workflows)
    max_field_attempts: int = 2           # field writes re-applied when a read-back differs

    def status(self, key: str) -> str:
        """The option name of a status key (see STATUS_KEYS)."""
        return self.status_names[key]


# W4.3.1: the gates an approved GitHub Issue's task must pass, per role (a role without gates cannot
# be approved; automation is disabled).
DEFAULT_INTAKE_GATES: dict[str, tuple[str, ...]] = {
    "backend": ("backend-tests", "backend-lint", "docs-check"),
    "cli": ("cli-lint", "docs-check"),
    "frontend": ("frontend-type-check", "frontend-build", "docs-check"),
    "coordination": ("docs-check",),
}


@dataclass(frozen=True)
class GitHubIntakeConfig:
    """W4.3.1: approved GitHub Issues become Worker tasks (intake.py). Off until an operator enables it.
    Approval rules are the `/feature` command rules (`command_authors`, `command_min_permission`)."""

    enabled: bool = False
    poll_interval_seconds: int = 60       # the Worker service polls at most this often
    max_issues_per_poll: int = 30         # changed Issues whose comments are read per poll
    max_spec_characters: int = 20000      # a longer Issue body is refused as a task specification
    role_gates: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: dict(DEFAULT_INTAKE_GATES))


@dataclass(frozen=True)
class GitHubPublishConfig:
    """W4.3.3: an approved GitHub Issue's feature is integrated, its own branch pushed, ONE Draft PR to its
    base branch opened, the human merge detected and the feature completed (publish.py). Off until an
    operator enables it. Fixed, not configurable: Draft PRs only, never a merge, never a forced push."""

    enabled: bool = False
    poll_interval_seconds: int = 60       # the Worker service checks at most this often
    git_timeout_seconds: int = 120        # one `git push`, `ls-remote` or `fetch` of the feature or base branch


# `github.planning` (W4.5: label-driven Issue planning, intake_plan.py). Off by default; needs `github.intake.enabled`
# (an approved plan becomes an intake feature). Who may request or approve: the `/feature` command rules
# (`command_authors`, `command_min_permission`). Issue #96 `subscription_recovery` (off by default): an exhausted
# Claude Code subscription makes the SAME plan request wait for its reset instead of needing an operator
# (planning_subscription.py; budget: `subscription_max_rechecks`, `subscription_max_wait_seconds`; interval:
# `worker.retry.subscription.recheck_interval_seconds`).
_BOT_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\[bot\]$")
_WORKFLOW_PATH_RE = re.compile(r"^\.github/workflows/[A-Za-z0-9._-]{1,80}\.ya?ml$")
_FILE_RE = re.compile(r"^(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class GitHubPlanningConfig:  # pylint: disable=too-many-instance-attributes
    """W4.5: label-driven planning and approval of GitHub Issues (intake_plan.py). Off until an operator enables it."""

    enabled: bool = False
    provider: str = "claude"              # a Claude Code provider profile: its subscription login, never an API key
    model: str = "opus"                   # validated like a role model ("default": the CLI's own default)
    timeout_seconds: int = 900            # one planner invocation (no tools; outside the checkout)
    max_attempts: int = 2                 # planner invocations per request; a rejected plan is fed back once
    max_tasks: int = 4                    # at most one task per role, and at most this many tasks
    max_instructions_characters: int = 6000
    receipt_author: str = "github-actions[bot]"   # the only author whose approval receipts are read (evidence only)
    receipt_workflow: str = ".github/workflows/worker-issue-labels.yml"  # the run behind a receipt must be this
    receipt_wait_seconds: int = 900       # a `worker:approve` label without a receipt for this long is refused
    conventions_files: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")  # read from the checkout into the prompt
    max_conventions_characters: int = 6000
    subscription_recovery: bool = False   # Issue #96: a planner run that reports an exhausted Claude Code subscription
                                          # gives its attempt back and the SAME request waits for the reset
    subscription_max_rechecks: int = 36   # Issue #96: still exhausted at this many rechecks: operator attention
                                          # (planning's own budget: 36 x the 900 s recheck = 9 h without a reset time)
    subscription_max_wait_seconds: int = 604800  # Issue #96: one request waits at most this long from its first notice


# `github.review` (W4.6.1: the advisory, independent AI review of an approved GitHub Issue's Draft PR, review.py). Off
# by default. A Claude Code reviewer (no tools, the operator's subscription): an operator starts one with `python -m
# feature_coordinator github review run FEATURE --apply` (R1, in the foreground), and — R2 — once enabled, the Worker
# service starts one by itself for each verified Draft PR, as a separate process it watches at most every
# `poll_interval_seconds` (review_worker.py). There is no fallback provider and no Codex reviewer yet, and nothing
# here can merge. W4.8.2 `subscription_recovery` (off by default): an exhausted subscription makes the review wait for
# its reset instead of using an attempt — never another provider, model or billing method.
INDEPENDENCE_MODES = ("prefer", "require")


@dataclass(frozen=True)
class GitHubReviewConfig:  # pylint: disable=too-many-instance-attributes
    """W4.6.1: the independent AI review of a published Draft PR (review.py). Off until an operator enables it."""

    enabled: bool = False
    provider: str = "claude"              # a Claude Code provider profile: its subscription login, never an API key
    model: str = "opus"                   # validated like a role model ("default": the CLI's own default)
    independence: str = "prefer"          # prefer | require: require refuses a reviewer no more independent than
                                          # the implementing agents (same provider kind and model)
    timeout_seconds: int = 600            # one reviewer invocation (no tools; outside the checkout)
    max_attempts: int = 1                 # reviewer invocations per review entry (each one subscription request)
    unavailable_wait_seconds: int = 3600  # a reviewer unavailable for this long makes the review ERROR
    max_diff_characters: int = 150000     # a larger diff is not reviewed (ERROR), never truncated
    max_findings: int = 30                # more findings than this is invalid reviewer output
    poll_interval_seconds: int = 60       # R2: the Worker service's review step (start, watch, collect) at most
                                          # this often; it never waits for the model
    subscription_recovery: bool = False   # W4.8.2: a reviewer that reports an exhausted Claude Code subscription
                                          # gives its attempt back and the SAME review waits for the reset (timing:
                                          # worker.retry.subscription; review.py); off: such a run uses its attempt
    subscription_max_wait_seconds: int = 604800  # W4.8.2: one review waits at most this long for the subscription,
                                          # from its first limit notice; beyond it the review is ERROR
    subscription_max_rechecks: int = 36   # W4.8.2: still exhausted at this many rechecks: the review is ERROR;


# `github.repair` (W4.8.1: autonomous repair of an approved GitHub Issue's Draft PR after its independent AI review
# requested changes, repair.py). Off by default: an operator enables it explicitly. It needs the AI review
# (`github.review.enabled`, which itself needs intake and publication): a repair only ever answers a REQUEST_CHANGES
# review of the publisher's verified head. At most two attempts per feature and two agent launches per attempt (fixed
# ceilings, like the other v5 bounds); nothing here can merge.
MAX_REPAIR_ATTEMPTS = 2  # the ceiling: a configuration can lower it, never raise it
MAX_LAUNCHES_PER_ATTEMPT = 2  # the ceiling of an attempt's own launch budget (never `worker.max_launches_per_task`)


@dataclass(frozen=True)
class GitHubRepairConfig:
    """W4.8.1: the autonomous repair of a published Draft PR (repair.py). Off until an operator enables it."""

    enabled: bool = False
    max_attempts: int = 2              # repair attempts per feature, each counted BEFORE its agent starts (1..2)
    max_launches_per_attempt: int = 2  # agent launches of one attempt, each counted BEFORE it starts, never refunded
    #                                    (1..2); a second one only after a retryable outcome (autonomy.apply_outcome)
    poll_interval_seconds: int = 60    # the Worker service's repair step at most this often (10..3600)


# `github.revision` (W4.6.2, Issue #67: an operator's revision of an approved GitHub Issue's Draft PR after its AI
# review, revision.py). Off by default. A revision runs through the repair step (repair.py) with that step's poll
# interval and its attempts' launch budget (`github.repair.max_launches_per_attempt`), whether or not
# `github.repair.enabled` (the AUTOMATIC repair) is on. Only an operator's command starts one; nothing here can merge.
MAX_REVISIONS = 10  # the ceiling: a configuration can lower it, never raise it


@dataclass(frozen=True)
class GitHubRevisionConfig:
    """W4.6.2: operator-requested revisions of a published Draft PR (revision.py). Off until an operator enables it."""

    enabled: bool = False
    max_revisions: int = 3             # revisions per feature that re-opened its task (1..10); a request cancelled or
    #                                    refused before that is not counted


# `github.merge` (W4.6.3, Issue #53: the Worker merges an approved GitHub Issue's Draft PR into `dev` by itself once
# every condition of automerge.py holds, the operator's signed authorization of that Issue included). Off by default.
# The target branch is a constant, not a setting. Who may sign: `github.integration.operators` with
# `github.integration.allowed_signers` (integration jobs themselves can stay off).
AUTOMATIC_MERGE_BASE = "dev"
MAX_REQUIRED_CHECKS = 20


@dataclass(frozen=True)
class GitHubMergeConfig:
    """W4.6.3: the automatic merge of a published Draft PR into `dev` (automerge.py). Off until an operator enables."""

    enabled: bool = False
    authorizations: str = ""           # absolute directory of the signed records, one per Issue: issue-<N>.json and
    #                                    issue-<N>.json.sig, outside every checkout; deleting a record revokes it
    required_checks: tuple[str, ...] = ()  # GitHub checks that must have succeeded on the PR head (any other check
    #                                    GitHub reports there must not have failed or still run)
    poll_interval_seconds: int = 60    # the Worker service's merge step at most this often (10..3600)


@dataclass(frozen=True)
class GitHubConfig:  # pylint: disable=too-many-instance-attributes
    """The GitHub Issues adapter (Phase 4). No credentials: `gh` uses its existing login."""

    repository: str = "spyderbg/mx-admin-cloud"
    coordinator_id: str = "mx-admin-cloud.feature-coordinator"
    transport: str = "gh-cli"
    gh_executable: str = "gh"
    hostname: str = "github.com"
    write_scope: str = "test-features-only"
    test_title_prefix: str = "[Feature Coordinator Test] "
    command_authors: tuple[str, ...] = ("spyderbg",)
    command_min_permission: str = "write"
    request_timeout_seconds: float = 30.0
    max_retries: int = 3
    backoff_base_seconds: float = 1.0
    max_backoff_seconds: float = 30.0
    max_rate_limit_wait_seconds: float = 120.0
    min_write_interval_seconds: float = 1.0
    sync_lock_timeout_seconds: float = 120.0
    create_settle_seconds: float = 5.0
    max_pages: int = 20
    project: GitHubProjectConfig = field(default_factory=GitHubProjectConfig)
    intake: GitHubIntakeConfig = field(default_factory=GitHubIntakeConfig)
    publish: GitHubPublishConfig = field(default_factory=GitHubPublishConfig)
    planning: GitHubPlanningConfig = field(default_factory=GitHubPlanningConfig)
    review: GitHubReviewConfig = field(default_factory=GitHubReviewConfig)
    repair: GitHubRepairConfig = field(default_factory=GitHubRepairConfig)  # W4.8.1
    revision: GitHubRevisionConfig = field(default_factory=GitHubRevisionConfig)  # W4.6.2
    merge: GitHubMergeConfig = field(default_factory=GitHubMergeConfig)  # W4.6.3
    integration: GitHubIntegrationConfig = field(default_factory=GitHubIntegrationConfig)  # W4.7, integration_config.py

    @property
    def owner(self) -> str:
        """The repository owner (user or organization)."""
        return self.repository.split("/", 1)[0]


# W1 (D-20): where the host-side broker reads the upstream credential. `none` (the default)
# leaves real runners unavailable; `api-key-file` is a per-token-billed provider API key that
# the operator provisions on the host. A subscription login cannot be brokered.
BROKER_CREDENTIAL_SOURCES = ("none", "api-key-file")


@dataclass(frozen=True)
class BrokerConfig:  # pylint: disable=too-many-instance-attributes
    """The host-side authentication broker (W1: D-20, D-21). It holds no secret itself: only
    where the broker reads its upstream credential (an absolute host path per provider) and
    the limits it applies to every run."""

    credential_source: str = "none"
    api_key_files: Mapping[str, str] = field(default_factory=dict)
    max_request_bytes: int = 32 * 1024 * 1024
    max_response_bytes: int = 64 * 1024 * 1024
    upstream_idle_timeout_seconds: float = 300.0
    max_request_seconds: float = 1800.0
    max_requests_per_run: int = 1000
    max_concurrent_requests: int = 8
    handshake_timeout_seconds: float = 30.0


@dataclass(frozen=True)
class ProjectConfig:  # pylint: disable=too-many-instance-attributes
    """The full coordinator configuration for one repository."""

    repository: str
    base_branch: str
    roles: Mapping[str, RoleConfig]
    protected: tuple[str, ...]
    approval_required: tuple[str, ...]
    providers: Mapping[str, ProviderProfile]
    gates: Mapping[str, tuple[str, ...]]
    branch_pattern: str = "feature/{slug}"
    pr_policy: str = "one-after-all-gates"
    state_app_dir: str = "mx-admin-agents"
    allowed_state_filesystems: tuple[str, ...] = ("ext4", "ext3", "ext2", "xfs", "btrfs", "f2fs", "tmpfs")
    lint_gates: Mapping[str, LintGate] = field(default_factory=dict)
    unsafe_gates: Mapping[str, str] = field(default_factory=dict)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    worker: WorkerConfig = field(default_factory=WorkerConfig)
    broker: BrokerConfig = field(default_factory=BrokerConfig)
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate(self)

    def role(self, name: str) -> RoleConfig:
        """The role named *name*. Raises ConfigError for an unknown role."""
        try:
            return self.roles[name]
        except KeyError as exc:
            raise ConfigError(f"unknown role {name!r}; roles are {list(self.roles)}") from exc

    def provider_for(self, role: str) -> ProviderProfile:
        """The provider profile configured for *role*."""
        return self.providers[self.role(role).provider]

    def model_for(self, role: str) -> str:
        """The model *role* runs with: its own `model`, else its provider's; '' = the CLI default."""
        cfg = self.role(role)
        if cfg.model == MODEL_DEFAULT:
            return ""
        if cfg.model:
            return cfg.model
        profile = self.provider_for(role)
        model = getattr(profile, "model", "")
        return "" if model == MODEL_DEFAULT else model

    @property
    def gate_names(self) -> tuple[str, ...]:
        """Every configured gate: command gates and lint gates."""
        return (*self.gates, *self.lint_gates)

    def branch_for(self, slug: str) -> str:
        """The single feature branch name for *slug*."""
        if not _SLUG_RE.fullmatch(slug):
            raise ConfigError(f"invalid feature slug {slug!r} (lowercase letters, digits, '-'; max 48)")
        return self.branch_pattern.format(slug=slug)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _check_pattern(pattern: str, *, allow_glob: bool) -> None:
    if not pattern or pattern.startswith("/") or "\\" in pattern or "\x00" in pattern:
        raise ConfigError(f"path pattern {pattern!r} must be a non-empty relative POSIX path")
    segments = pattern.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise ConfigError(f"path pattern {pattern!r} must not contain empty, '.' or '..' segments")
    if allow_glob and len(segments) > 1 and segments[0] == "**":
        segments = segments[1:]  # leading "**/": the rest may match at any depth
    body = segments[:-1] if segments[-1] == "**" else segments
    for seg in body:
        if not _SEGMENT_RE.fullmatch(seg) or "**" in seg:
            raise ConfigError(f"path pattern {pattern!r} has an unsupported segment {seg!r}")
        if "*" in seg and not allow_glob:
            raise ConfigError(f"owned/excluded pattern {pattern!r} may only be '<dir>/**' or an exact path")


@lru_cache(maxsize=None)
def pattern_regex(pattern: str) -> re.Pattern[str]:
    """The compiled form of a path pattern: THE definition of matches() (fsguard builds its unions from it)."""
    any_depth = pattern.startswith("**/")
    body = pattern[3:] if any_depth else pattern
    subtree = body.endswith("/**")
    body = body[:-3] if subtree else body
    parts = [re.escape(seg).replace(r"\*", "[^/]*") for seg in body.split("/")]
    return re.compile(("(?:.*/)?" if any_depth else "") + "/".join(parts) + ("(/.*)?" if subtree else "") + r"\Z")


def matches(pattern: str, rel: str) -> bool:
    """True if the repository-relative POSIX path *rel* matches *pattern*."""
    return bool(pattern_regex(pattern).match(rel))


def _prefix(pattern: str) -> tuple[str, bool]:
    """(path, is_subtree) for an owned pattern."""
    if pattern.endswith("/**"):
        return pattern[:-3], True
    return pattern, False


def _overlaps(a: str, b: str) -> bool:
    (pa, tree_a), (pb, tree_b) = _prefix(a), _prefix(b)
    if pa == pb:
        return True
    if tree_a and pb.startswith(pa + "/"):
        return True
    return tree_b and pa.startswith(pb + "/")


def _scope_overlap(a: RoleConfig, b: RoleConfig) -> list[tuple[str, str]]:
    """Owned-pattern pairs of two roles that overlap. Role scopes must be strictly disjoint."""
    return [(pa, pb) for pa in a.owned for pb in b.owned if _overlaps(pa, pb)]


def _validate_roles(config: ProjectConfig) -> None:
    if tuple(config.roles) != ROLES:
        raise ConfigError(f"roles must be exactly {ROLES} in this order, got {tuple(config.roles)}")
    for name, role in config.roles.items():
        if role.name != name:
            raise ConfigError(f"role key {name!r} does not match its name {role.name!r}")
        if role.max_writers != MAX_WRITERS_PER_ROLE:
            raise ConfigError(f"role {name!r}: max_writers is fixed to {MAX_WRITERS_PER_ROLE} (v5 ceiling)")
        if role.provider not in config.providers:
            raise ConfigError(f"role {name!r}: unknown provider {role.provider!r}")
        try:
            check_model(config.providers[role.provider].kind, role.model, where=f"role {name!r}")
        except ProviderError as exc:
            raise ConfigError(str(exc)) from exc
        if not role.owned:
            raise ConfigError(f"role {name!r}: owned paths must not be empty")
        for pattern in (*role.owned, *role.excluded):
            _check_pattern(pattern, allow_glob=False)
    names = list(config.roles)
    for i, first in enumerate(names):
        for second in names[i + 1:]:
            clashes = _scope_overlap(config.roles[first], config.roles[second])
            if clashes:
                raise ConfigError(f"roles {first!r} and {second!r} have overlapping write scopes: {clashes}")


def validate(config: ProjectConfig) -> None:
    """Raise ConfigError unless *config* respects every structural rule and v5 ceiling."""
    _validate_roles(config)
    if config.pr_policy != "one-after-all-gates":
        raise ConfigError("pr_policy is fixed to 'one-after-all-gates' (one final PR per feature)")
    if "{slug}" not in config.branch_pattern or not config.branch_pattern.startswith("feature/"):
        raise ConfigError("branch_pattern must be 'feature/...{slug}...'")
    for pattern in (*config.protected, *config.approval_required):
        _check_pattern(pattern, allow_glob=True)
    for name, argv in config.gates.items():
        if not argv or not all(isinstance(arg, str) and arg for arg in argv):
            raise ConfigError(f"gate {name!r} must be a non-empty argv list of strings")
    _validate_test_environment(config)
    _validate_gates_and_runtime(config)
    validate_broker(config.broker, config.providers)
    _validate_github(config.github)
    _validate_intake(config)
    validate_planning(config)
    validate_review(config)
    validate_repair(config)
    validate_revision(config)
    validate_merge(config)
    _validate_worker(config.worker)
    if not config.allowed_state_filesystems or any(fs.startswith("fuse") for fs in config.allowed_state_filesystems):
        raise ConfigError("allowed_state_filesystems must be non-empty and must not include FUSE filesystems")


def _validate_test_environment(config: ProjectConfig) -> None:
    """Fail closed on a policy written before the test environment moved into test_environment/."""
    def covered(patterns: Iterable[str], pattern: str) -> bool:
        probe = pattern[:-2] + "probe" if pattern.endswith("/**") else pattern
        return any(matches(p, probe) for p in patterns)
    hint = "; migrate the file with scripts/migrate_project_config.py"
    listed = (*config.protected, *config.approval_required, *(p for r in config.roles.values() for p in r.excluded))
    stale = sorted(set(listed) & set(RELOCATED_PATHS))
    if stale:
        raise ConfigError(f"pre-relocation test environment path(s) {stale}, now under test_environment/{hint}")
    for pattern in TEST_ENVIRONMENT_PROTECTED:
        if not covered(config.protected, pattern):
            raise ConfigError(f"protected_paths must cover {pattern!r}{hint}")
    toml = TEST_ENVIRONMENT_APPROVAL_REQUIRED
    if covered(config.protected, toml):
        return
    if not covered(config.approval_required, toml):
        raise ConfigError(f"approval_required_paths must cover {toml!r}{hint}")
    for name, role in config.roles.items():
        if covered(role.owned, toml) and not covered(role.excluded, toml):
            raise ConfigError(f"role {name!r} owns {toml!r} without excluding it, so it needs no approval grant{hint}")


def _validate_gates_and_runtime(config: ProjectConfig) -> None:
    clash = set(config.gates) & set(config.lint_gates)
    if clash:
        raise ConfigError(f"gate names must be unique across command and lint gates: {sorted(clash)}")
    for name, lint in config.lint_gates.items():
        if lint.policy not in LINT_POLICIES:
            raise ConfigError(f"lint gate {name!r}: policy must be one of {LINT_POLICIES} (D-19: new findings block)")
        for rel in (lint.root, *(f"{lint.root}/{t}" for t in lint.targets)):
            _check_pattern(rel, allow_glob=False)
        if not lint.targets:
            raise ConfigError(f"lint gate {name!r} needs at least one target")
    unknown = set(config.unsafe_gates) - set(config.gate_names)
    if unknown:
        raise ConfigError(f"unsafe_gates names unknown gates: {sorted(unknown)}")
    _validate_runtime(config)


def _validate_runtime(config: ProjectConfig) -> None:
    runtime = config.runtime
    if runtime.containment not in CONTAINMENT_MODES:
        raise ConfigError(f"runtime.containment must be one of {CONTAINMENT_MODES}; write-capable runs are "
                          "never unconfined")
    if runtime.gate_network:
        raise ConfigError("runtime.gate_network is fixed to false: gates run offline")
    for name in ("task_timeout_seconds", "heartbeat_interval_seconds", "stale_heartbeat_seconds",
                 "terminate_grace_seconds", "gate_timeout_seconds"):
        if getattr(runtime, name) <= 0:
            raise ConfigError(f"runtime.{name} must be positive")
    if runtime.stale_heartbeat_seconds <= runtime.heartbeat_interval_seconds:
        raise ConfigError("runtime.stale_heartbeat_seconds must exceed heartbeat_interval_seconds")
    for pattern in runtime.secret_patterns:
        _check_pattern(pattern, allow_glob=True)
    unknown_roles = set(runtime.role_commands) - set(config.roles)
    if unknown_roles:
        raise ConfigError(f"runtime.role_commands names unknown roles: {sorted(unknown_roles)}")
    if runtime.execution_backend not in EXECUTION_BACKENDS:
        raise ConfigError(f"runtime.execution_backend must be one of {EXECUTION_BACKENDS}")
    validate_hardening(runtime)
    interpreter = runtime.python_interpreter
    if interpreter != "auto" and (not interpreter.startswith("/") or any(c.isspace() for c in interpreter)):
        raise ConfigError("runtime.python_interpreter must be 'auto' or an absolute path without whitespace")
    for role, commands in runtime.role_commands.items():
        for command in commands:
            _check_role_command(role, command)


def validate_broker(broker: BrokerConfig, providers: Mapping[str, Any]) -> None:
    """Raise ConfigError unless *broker* is valid for the configured *providers*."""
    cli_providers = {name for name, p in providers.items() if not isinstance(p, OpenAICompatibleProfile)}
    if broker.credential_source not in BROKER_CREDENTIAL_SOURCES:
        raise ConfigError(f"broker.credential_source must be one of {BROKER_CREDENTIAL_SOURCES}")
    for name, path in broker.api_key_files.items():
        if name not in cli_providers:
            raise ConfigError(f"broker.api_key_files: {name!r} is not a Claude Code or Codex provider")
        if not str(path).startswith("/") or "\x00" in str(path) or ".." in str(path).split("/"):
            raise ConfigError(f"broker.api_key_files[{name!r}] must be an absolute host path without '..'")
    if broker.api_key_files and broker.credential_source != "api-key-file":
        raise ConfigError("broker.api_key_files is only used with credential_source: api-key-file")
    for name in ("max_request_bytes", "max_response_bytes", "upstream_idle_timeout_seconds", "max_request_seconds",
                 "max_requests_per_run", "max_concurrent_requests", "handshake_timeout_seconds"):
        if getattr(broker, name) <= 0:
            raise ConfigError(f"broker.{name} must be positive")
    if broker.max_request_bytes > 256 * 1024 * 1024 or broker.max_concurrent_requests > 64:
        raise ConfigError("broker.max_request_bytes is capped at 256 MiB and max_concurrent_requests at 64")


def _validate_worker(worker: WorkerConfig) -> None:
    for name in ("max_parallel", "idle_poll_seconds", "heartbeat_seconds", "max_launches_per_task",
                 "transient_initial_delay_seconds", "transient_max_delay_seconds",
                 "subscription_recheck_interval_seconds", "startup_failure_limit"):
        if getattr(worker, name) < 1:
            raise ConfigError(f"worker.{name} must be at least 1")
    for name in ("transient_max_attempts", "subscription_max_rechecks", "validation_max_attempts"):
        if getattr(worker, name) < 0:
            raise ConfigError(f"worker.{name} must not be negative (bounded retries; 0 = none)")
    if worker.transient_max_delay_seconds < worker.transient_initial_delay_seconds:
        raise ConfigError("worker.retry.transient.max_delay_seconds must be at least initial_delay_seconds")
    if not 3600 <= worker.subscription_max_wait_seconds <= 8 * 86400:
        raise ConfigError("worker.retry.subscription.max_wait_seconds must be 3600..691200")


def _check_role_command(role: str, command: str) -> None:
    """A Claude Code Bash prefix rule: no bare `python`/`python3` (W2: it may not exist, e.g. on
    Ubuntu 24.04) and no placeholder other than a leading {python}."""
    body = command[len(PYTHON_PLACEHOLDER):] if command.startswith(PYTHON_PLACEHOLDER + " ") else command
    first = command.split(" ", 1)[0]
    if not command.strip() or "{" in body or "}" in body:
        raise ConfigError(f"runtime.role_commands[{role!r}]: {command!r} may only use a leading {PYTHON_PLACEHOLDER}")
    if first in ("python", "python3") or first.startswith("python3."):
        raise ConfigError(f"runtime.role_commands[{role!r}]: {command!r} names a bare interpreter; use "
                          f"{PYTHON_PLACEHOLDER} (resolved from runtime.python_interpreter)")


def _validate_github(github: GitHubConfig) -> None:
    if not _REPO_RE.fullmatch(github.repository):
        raise ConfigError(f"github.repository must be 'owner/name', got {github.repository!r}")
    if not _COORDINATOR_ID_RE.fullmatch(github.coordinator_id):
        raise ConfigError("github.coordinator_id must be 3-64 characters: lowercase letters, digits, '.', '_', '-'")
    if github.transport not in GITHUB_TRANSPORTS:
        raise ConfigError(f"github.transport must be one of {GITHUB_TRANSPORTS}")
    if github.write_scope not in GITHUB_WRITE_SCOPES:
        raise ConfigError(f"github.write_scope must be one of {GITHUB_WRITE_SCOPES}")
    if github.command_min_permission not in COMMAND_PERMISSIONS:
        raise ConfigError(f"github.command_min_permission must be one of {COMMAND_PERMISSIONS}")
    bad = [login for login in github.command_authors if not _LOGIN_RE.fullmatch(login)]
    if bad:
        raise ConfigError(f"github.command_authors has invalid logins: {bad}")
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", github.hostname):
        raise ConfigError("github.hostname must be a plain host name")
    if not github.gh_executable or "\x00" in github.gh_executable:
        raise ConfigError("github.gh_executable must be a program name or path")
    for name in ("request_timeout_seconds", "backoff_base_seconds", "max_backoff_seconds",
                 "max_rate_limit_wait_seconds", "sync_lock_timeout_seconds"):
        if getattr(github, name) <= 0:
            raise ConfigError(f"github.{name} must be positive")
    if github.min_write_interval_seconds < 0 or github.create_settle_seconds < 0:
        raise ConfigError("github.min_write_interval_seconds and create_settle_seconds must not be negative")
    if not 0 <= github.max_retries <= 10 or not 1 <= github.max_pages <= 100:
        raise ConfigError("github.max_retries must be 0..10 and github.max_pages 1..100")
    _validate_project(github.project)


def _validate_intake(config: ProjectConfig) -> None:
    intake, where = config.github.intake, "github.intake"
    if intake.poll_interval_seconds < 10:
        raise ConfigError(f"{where}.poll_interval_seconds must be at least 10 (GitHub is polled, never hammered)")
    if not 1 <= intake.max_issues_per_poll <= 100:
        raise ConfigError(f"{where}.max_issues_per_poll must be 1..100")
    if not 100 <= intake.max_spec_characters <= 65536:
        raise ConfigError(f"{where}.max_spec_characters must be 100..65536 (GitHub's body limit)")
    for role, gates in intake.role_gates.items():
        if role not in config.roles:
            raise ConfigError(f"{where}.role_gates: unknown role {role!r}")
        if not gates:
            raise ConfigError(f"{where}.role_gates[{role!r}] needs at least one gate (an approved task is always "
                              "verified)")
        unknown = [gate for gate in gates if gate not in config.gate_names]
        if unknown and intake.enabled:  # a configuration with other gates is valid while the intake is off
            raise ConfigError(f"{where}.role_gates[{role!r}]: unknown gates {unknown}")
    publish = config.github.publish
    if publish.poll_interval_seconds < 10:
        raise ConfigError("github.publish.poll_interval_seconds must be at least 10 (GitHub is polled, never hammered)")
    if not 10 <= publish.git_timeout_seconds <= 1800:
        raise ConfigError("github.publish.git_timeout_seconds must be 10..1800")


def validate_planning(config: Any) -> None:  # pylint: disable=too-many-branches
    """ConfigError unless `config.github.planning` is valid for this ProjectConfig."""
    planning, where = config.github.planning, "github.planning"
    if planning.enabled and not config.github.intake.enabled:
        raise ConfigError(f"{where}.enabled needs github.intake.enabled (an approved plan becomes an intake feature)")
    if planning.enabled:  # an existing configuration without this section keeps loading whatever it names
        profile = config.providers.get(planning.provider)
        if profile is None:
            raise ConfigError(f"{where}.provider: unknown provider {planning.provider!r}")
        if getattr(profile, "kind", None) is not ProviderKind.CLAUDE_CODE:
            raise ConfigError(f"{where}.provider must be a Claude Code provider (the subscription-authenticated CLI)")
        try:
            check_model(profile.kind, planning.model, where=where)
        except ProviderError as exc:
            raise ConfigError(str(exc)) from exc
    if not 60 <= planning.timeout_seconds <= 3600:
        raise ConfigError(f"{where}.timeout_seconds must be 60..3600")
    if not 1 <= planning.max_attempts <= 3:
        raise ConfigError(f"{where}.max_attempts must be 1..3 (each attempt is one subscription request)")
    if not 1 <= planning.max_tasks <= len(config.roles):
        raise ConfigError(f"{where}.max_tasks must be 1..{len(config.roles)} (at most one task per role)")
    if not 500 <= planning.max_instructions_characters <= 20000:
        raise ConfigError(f"{where}.max_instructions_characters must be 500..20000")
    if not _BOT_LOGIN_RE.fullmatch(planning.receipt_author):
        raise ConfigError(f"{where}.receipt_author must be a GitHub App bot login (`name[bot]`); an ordinary "
                          "account is never accepted as receipt author")
    if not _WORKFLOW_PATH_RE.fullmatch(planning.receipt_workflow):
        raise ConfigError(f"{where}.receipt_workflow must be a file under .github/workflows/")
    if not 60 <= planning.receipt_wait_seconds <= 86400:
        raise ConfigError(f"{where}.receipt_wait_seconds must be 60..86400")
    bad = [name for name in planning.conventions_files
           if not _FILE_RE.fullmatch(name) or any(seg in (".", "..") for seg in name.split("/"))]
    if bad:
        raise ConfigError(f"{where}.conventions_files must name repository files, got {bad}")
    if not 0 <= planning.max_conventions_characters <= 20000:
        raise ConfigError(f"{where}.max_conventions_characters must be 0..20000")
    if not 1 <= planning.subscription_max_rechecks <= 200:
        raise ConfigError(f"{where}.subscription_max_rechecks must be 1..200")
    if not 3600 <= planning.subscription_max_wait_seconds <= 8 * 86400:
        raise ConfigError(f"{where}.subscription_max_wait_seconds must be 3600..691200")


def reviewer_problem(config: Any) -> str:
    """Why `github.review`'s provider and model cannot be the reviewer ('' : they can): an unknown provider, one that
    is not Claude Code (no other reviewer is implemented), or a model the provider does not accept. Checked at load
    time when the Draft PR review is enabled (validate_review), and at use time by the W4.7 M4 integration review,
    which uses the same reviewer without requiring `github.review.enabled`. Never a fallback to another provider."""
    review, where = config.github.review, "github.review"
    profile = config.providers.get(review.provider)
    if profile is None:
        return f"{where}.provider: unknown provider {review.provider!r}"
    if getattr(profile, "kind", None) is not ProviderKind.CLAUDE_CODE:
        return (f"{where}.provider must be a Claude Code provider (R1: the subscription-authenticated Claude Code "
                "CLI without tools; a Codex reviewer is not implemented)")
    try:
        check_model(profile.kind, review.model, where=where)
    except ProviderError as exc:
        return str(exc)
    return ""


def validate_review(config: Any) -> None:
    """ConfigError unless `config.github.review` is valid for this ProjectConfig."""
    review, where = config.github.review, "github.review"
    if review.enabled and not (config.github.intake.enabled and config.github.publish.enabled):
        raise ConfigError(f"{where}.enabled needs github.intake.enabled and github.publish.enabled (only the "
                          "published Draft PR of an approved GitHub Issue is reviewed)")
    if review.enabled:  # an existing configuration without this section keeps loading whatever it names
        problem = reviewer_problem(config)
        if problem:
            raise ConfigError(problem)
    if review.independence not in INDEPENDENCE_MODES:
        raise ConfigError(f"{where}.independence must be one of {list(INDEPENDENCE_MODES)}")
    bounds = {"timeout_seconds": (60, 1800), "max_attempts": (1, 3), "unavailable_wait_seconds": (60, 86400),
              "max_diff_characters": (1000, 400000), "max_findings": (1, 100), "poll_interval_seconds": (10, 3600),
              "subscription_max_wait_seconds": (3600, 8 * 86400), "subscription_max_rechecks": (1, 200)}
    for key, (low, high) in bounds.items():
        if not low <= getattr(review, key) <= high:
            raise ConfigError(f"{where}.{key} must be {low}..{high}")


def validate_repair(config: Any) -> None:
    """ConfigError unless `config.github.repair` is valid for this ProjectConfig."""
    repair, where = config.github.repair, "github.repair"
    if repair.enabled and not config.github.review.enabled:
        raise ConfigError(f"{where}.enabled needs github.review.enabled (a repair answers the independent AI review of "
                          "an approved GitHub Issue's Draft PR, which needs github.intake and github.publish)")
    bounds = {"max_attempts": (1, MAX_REPAIR_ATTEMPTS), "max_launches_per_attempt": (1, MAX_LAUNCHES_PER_ATTEMPT),
              "poll_interval_seconds": (10, 3600)}
    for key, (low, high) in bounds.items():
        if not low <= getattr(repair, key) <= high:
            raise ConfigError(f"{where}.{key} must be {low}..{high}")


def validate_revision(config: Any) -> None:
    """ConfigError unless `config.github.revision` is valid for this ProjectConfig."""
    revision, where = config.github.revision, "github.revision"
    if revision.enabled and not config.github.review.enabled:
        raise ConfigError(f"{where}.enabled needs github.review.enabled (a revision is bound to the independent AI "
                          "review of an approved GitHub Issue's Draft PR, and its new head needs a new one)")
    if not 1 <= revision.max_revisions <= MAX_REVISIONS:
        raise ConfigError(f"{where}.max_revisions must be 1..{MAX_REVISIONS}")


def validate_merge(config: Any) -> None:
    """ConfigError unless `config.github.merge` is valid for this ProjectConfig."""
    merge, where, signing = config.github.merge, "github.merge", config.github.integration
    if merge.enabled and not config.github.review.enabled:
        raise ConfigError(f"{where}.enabled needs github.review.enabled (only a PR whose exact head passed the "
                          "independent AI review is merged, which needs github.intake and github.publish)")
    if merge.enabled and config.base_branch != AUTOMATIC_MERGE_BASE:
        raise ConfigError(f"{where}.enabled needs base_branch {AUTOMATIC_MERGE_BASE!r}: nothing is ever merged "
                          "automatically into another branch")
    if merge.enabled and not (signing.operators and signing.allowed_signers):
        raise ConfigError(f"{where}.enabled needs github.integration.operators and github.integration.allowed_signers "
                          "(who may sign a merge authorization, and with which key)")
    path = merge.authorizations
    if (merge.enabled or path) and not (path.startswith("/") and re.fullmatch(r"[^\x00-\x1f\x7f]{2,1000}", path)):
        raise ConfigError(f"{where}.authorizations must be an absolute directory path")
    names = merge.required_checks
    if len(names) > MAX_REQUIRED_CHECKS or len(set(names)) != len(names) \
            or not all(name == name.strip() and re.fullmatch(r"[^\x00-\x1f\x7f]{1,100}", name) for name in names):
        raise ConfigError(f"{where}.required_checks must be a list of at most {MAX_REQUIRED_CHECKS} distinct check "
                          "names")
    if not 10 <= merge.poll_interval_seconds <= 3600:
        raise ConfigError(f"{where}.poll_interval_seconds must be 10..3600")


def _validate_project(project: GitHubProjectConfig) -> None:  # pylint: disable=too-many-branches
    if not project.enabled:
        return
    where = "github.project"
    if not _LOGIN_RE.fullmatch(project.owner):
        raise ConfigError(f"{where}.owner must be a GitHub login, got {project.owner!r}")
    if project.owner_type not in PROJECT_OWNER_TYPES:
        raise ConfigError(f"{where}.owner_type must be one of {PROJECT_OWNER_TYPES}")
    if project.number < 1 or not _PROJECT_NODE_RE.fullmatch(project.node_id):
        raise ConfigError(f"{where}.number must be positive and {where}.node_id a ProjectV2 node ID (PVT_…)")
    if project.number in project.protected_numbers:
        raise ConfigError(f"{where}.number {project.number} is listed in protected_numbers; it is never written")
    if any(n < 1 for n in project.protected_numbers):
        raise ConfigError(f"{where}.protected_numbers must be positive project numbers")
    if tuple(project.status_names) != STATUS_KEYS:
        raise ConfigError(f"{where}.status_names must map exactly {STATUS_KEYS}, in this order")
    if set(project.agent_names) != {*ROLES, FULL_PROJECT}:
        raise ConfigError(f"{where}.agent_names must map exactly {(*ROLES, FULL_PROJECT)}")
    for group in (project.status_names, project.agent_names):
        names = list(group.values())
        if len(set(names)) != len(names) or not all(_PROJECT_NAME_RE.fullmatch(n) for n in names):
            raise ConfigError(f"{where}: option names must be unique, 1-50 printable characters")
    for name, key in project.status_reuse.items():
        if key not in STATUS_KEYS or not _PROJECT_NAME_RE.fullmatch(name) or name in project.status_names.values():
            raise ConfigError(f"{where}.status_reuse: {name!r} → {key!r} is not a reusable status option")
    fields = [project.status_field, project.agent_field, project.feature_id_field, project.blocked_reason_field]
    if len(set(fields)) != 4 or not all(_PROJECT_NAME_RE.fullmatch(f) for f in fields) \
            or set(fields[1:]) & set(_BUILTIN_PROJECT_FIELDS):
        raise ConfigError(f"{where}: field names must be distinct, printable and not built-in project fields")
    views = (project.board_view, project.active_view)
    if len(set(views)) != 2 or not all(_PROJECT_NAME_RE.fullmatch(v) for v in views):
        raise ConfigError(f"{where}: board_view and active_view must be distinct, printable names")
    if project.item_settle_seconds < 0 or not 1 <= project.max_field_attempts <= 5:
        raise ConfigError(f"{where}.item_settle_seconds must not be negative; max_field_attempts must be 1..5")


# ---------------------------------------------------------------------------
# The mx-admin-cloud configuration
# ---------------------------------------------------------------------------

DEFAULT_PROTECTED = (
    ".git/**",
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "content/**",
    "data/**",
    "backend/data/**",
    "test_environment/mxfix/**",
    "test_environment/mxissues/**",
    "test_environment/testenv.local.toml",
)

# The test environment moved from scripts/ (and the repository root) into test_environment/ on
# 2026-10-30. A machine-local project file written before that protects the old locations, which
# leaves the new ones writable, so validation refuses it until it is migrated.
RELOCATED_PATHS = {
    "scripts/mxfix/**": "test_environment/mxfix/**",
    "scripts/mxissues/**": "test_environment/mxissues/**",
    "testenv.toml": "test_environment/testenv.toml",
    "testenv.local.toml": "test_environment/testenv.local.toml",
}
TEST_ENVIRONMENT_PROTECTED = ("test_environment/mxfix/**", "test_environment/mxissues/**",
                              "test_environment/testenv.local.toml")
TEST_ENVIRONMENT_APPROVAL_REQUIRED = "test_environment/testenv.toml"

DEFAULT_APPROVAL_REQUIRED = (
    "CLAUDE.md",
    "AGENTS.md",
    "README.md",
    ".gitignore",
    ".gitlab-ci.yml",
    "test_environment/testenv.toml",
    "scripts/deploy.sh",
    ".claude/**",
    ".cursor/**",
    ".opencode/**",
    ".aiassistant/**",
    ".agents/**",
    ".github/**",
    "docker/**",
    "docs_agents/architecture/**",
    "docs_agents/README.md",
)

DEFAULT_GATES: dict[str, tuple[str, ...]] = {
    "backend-tests": ("python", "-m", "pytest", "-q", "-p", "no:cacheprovider"),
    "contract-check": ("python", "scripts/export_openapi.py", "--docs-agents", "--check"),
    "docs-check": ("python", "scripts/check_docs_agents.py"),
    "frontend-type-check": ("npm", "run", "type-check"),
    # The build output goes to the sandbox's private /tmp: gates never write the checkout.
    "frontend-build": ("npm", "run", "build", "--", "--outDir", "/tmp/fc-frontend-dist", "--emptyOutDir"),
    "frontend-tests": ("npm", "run", "test:voices"),
    "frontend-tests-content": ("npm", "run", "test:content"),
    "frontend-tests-auth": ("npm", "run", "test:auth"),
    "coordinator-tests": ("python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "scripts/tests",
                          "feature_coordinator/tests"),
}

DEFAULT_LINT_GATES: dict[str, LintGate] = {
    "backend-lint": LintGate(root="backend", targets=("src",), pythonpath=("src",)),
    "cli-lint": LintGate(root="cli", targets=("src/kiddo_cli",), pythonpath=("src",)),
}

# None since the B-7 fix: the backend tests no longer reach the real content/ tree.
DEFAULT_UNSAFE_GATES: dict[str, str] = {}

DEFAULT_ROLE_COMMANDS: dict[str, tuple[str, ...]] = {
    # Claude Code Bash permission rules (prefix matches). Anything not listed is denied.
    # {python} is the discovered or configured interpreter (W2), never a bare `python`.
    "backend": ("{python} -m pytest:*", "{python} -m pylint:*", "{python} -m compileall:*"),
    "cli": ("{python} -m pytest:*", "{python} -m pylint:*", "kiddo-cli --help:*"),
    "coordination": ("{python} scripts/check_docs_agents.py:*",),
}


# The mx-admin-cloud board (Phase 4 extension). Project #1 ("mx-admin-cloud issues") belongs to the
# independent mxissues bug workflow and is never written.
MX_ADMIN_CLOUD_PROJECT = GitHubProjectConfig(
    enabled=True, owner="spyderbg", owner_type="user", number=2, node_id="PVT_kwHOACEIPc4BndH-",
    title="mx-admin-cloud automation", protected_numbers=(1,))


def default_config() -> ProjectConfig:
    """The approved mx-admin-cloud configuration (architecture §1, D-12, D-14)."""
    # W2 routing: Backend → Claude Code (Opus), CLI → Claude Code (Sonnet), Frontend → Codex (CLI
    # default), Automation → remote Qwen, disabled. Changing an agent or model is configuration only.
    roles = {
        "backend": RoleConfig("backend", "claude", ("backend/**", "docs_agents/backend/**"), ("backend/data/**",),
                              model="opus"),
        "cli": RoleConfig("cli", "claude", ("cli/**", "docs_agents/cli/**"), model="sonnet"),
        "frontend": RoleConfig("frontend", "codex", ("frontend/**", "docs_agents/frontend/**"), model=MODEL_DEFAULT),
        "automation": RoleConfig(
            "automation", "remote_qwen",
            ("scripts/**", "test_environment/**", "docs_agents/automation/**"),
            # testenv.toml sits inside test_environment/** but stays approval-required: an owned
            # path needs no grant, so it is excluded here to keep the grant requirement.
            ("test_environment/mxfix/**", "test_environment/mxissues/**", "test_environment/testenv.toml",
             "test_environment/testenv.local.toml", "scripts/deploy.sh"), enabled=False,
        ),
        "coordination": RoleConfig("coordination", "claude", ("docs_agents/coordination/**",), model="sonnet"),
    }
    return ProjectConfig(
        repository="mx-admin-cloud",
        base_branch="dev",
        roles=roles,
        protected=DEFAULT_PROTECTED,
        approval_required=DEFAULT_APPROVAL_REQUIRED,
        providers={"claude": CLAUDE_CODE, "codex": CODEX, "remote_qwen": REMOTE_QWEN},
        gates=dict(DEFAULT_GATES),
        lint_gates=dict(DEFAULT_LINT_GATES),
        unsafe_gates=dict(DEFAULT_UNSAFE_GATES),
        runtime=RuntimeConfig(role_commands=dict(DEFAULT_ROLE_COMMANDS)),
        github=GitHubConfig(project=MX_ADMIN_CLOUD_PROJECT),
    )


# ---------------------------------------------------------------------------
# Loading the documented YAML example
# ---------------------------------------------------------------------------

def _require(data: Mapping[str, Any], key: str, expected: Any = None) -> Any:
    if key not in data:
        raise ConfigError(f"missing configuration key {key!r}")
    if expected is not None and data[key] != expected:
        raise ConfigError(f"{key!r} is fixed to {expected!r}, got {data[key]!r}")
    return data[key]


def config_from_mapping(data: Mapping[str, Any]) -> ProjectConfig:
    """Build and validate a ProjectConfig from the YAML structure of the example file."""
    _require(data, "schema_version", SCHEMA_VERSION)
    _require(data, "execution_host", "single-linux")
    _require(data, "checkout_mode", "shared-single-feature")
    git = _require(data, "git")
    for flag in ("single_mutation_coordinator", "serialize_commits_push_branch_and_pr", "no_agent_branch_switches",
                 "no_per_agent_worktrees"):
        if git.get(flag) is not True:
            raise ConfigError(f"git.{flag} is a fixed v5 ceiling and must be true")
    feature = _require(data, "feature")
    roles = {
        name: RoleConfig(
            name=name,
            provider=str(spec["provider"]),
            owned=tuple(spec["owned_paths"]),
            excluded=tuple(spec.get("excluded_paths", ())),
            max_writers=int(spec.get("max_writers", MAX_WRITERS_PER_ROLE)),
            model=str(spec.get("model", "") or ""),
            enabled=_bool(spec.get("enabled", True), f"roles.{name}.enabled"),
        )
        for name, spec in dict(_require(data, "roles")).items()
    }
    providers: dict[str, ProviderProfile] = {}
    try:
        for name, spec in dict(_require(data, "providers")).items():
            profile = profile_from_mapping(name, spec)
            if isinstance(profile, OpenAICompatibleProfile):
                check_effective_input(profile, spec.get("effective_max_input_tokens"))
                if "base_url" in spec or "api_key" in spec:
                    raise ConfigError(f"provider {name!r}: endpoints and keys come from the environment only")
            providers[name] = profile
    except ProviderError as exc:
        raise ConfigError(str(exc)) from exc
    state = dict(data.get("state", {}))
    return ProjectConfig(
        lint_gates={name: LintGate(root=str(spec["root"]), targets=tuple(spec["targets"]),
                                   pythonpath=tuple(spec.get("pythonpath", ())),
                                   policy=str(spec.get("policy", "block-new")))
                    for name, spec in dict(data.get("lint_gates", {})).items()},
        unsafe_gates={str(k): str(v) for k, v in dict(data.get("unsafe_gates", {})).items()},
        runtime=_runtime_from_mapping(dict(data.get("runtime", {}))),
        github=_github_from_mapping(dict(data.get("github", {}))),
        worker=_worker_from_mapping(dict(data.get("worker") or {})),
        broker=broker_from_mapping(dict(data.get("broker") or {})),
        repository=str(_require(data, "repository")),
        base_branch=str(_require(feature, "base_branch")),
        branch_pattern=str(_require(feature, "branch_pattern")),
        pr_policy=str(_require(feature, "pr_policy")),
        roles=roles,
        protected=tuple(_require(data, "protected_paths")),
        approval_required=tuple(_require(data, "approval_required_paths")),
        providers=providers,
        gates={name: tuple(argv) for name, argv in dict(_require(data, "gates")).items()},
        state_app_dir=str(state.get("app_dir", "mx-admin-agents")),
        allowed_state_filesystems=tuple(state.get("allowed_filesystems", ProjectConfig.allowed_state_filesystems)),
    )


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be true or false")
    return value


def _runtime_from_mapping(data: Mapping[str, Any]) -> RuntimeConfig:
    defaults = RuntimeConfig()
    known = set(RuntimeConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown runtime keys: {sorted(unknown)}")
    values: dict[str, Any] = {}
    for key in known:
        if key not in data:
            continue
        default = getattr(defaults, key)
        raw = data[key]
        if key == "role_commands":
            values[key] = {str(r): tuple(str(c) for c in cmds) for r, cmds in dict(raw).items()}
        elif key == "native_hardening":
            values[key] = hardening_from_mapping(dict(raw or {}))
        elif isinstance(default, tuple):
            values[key] = tuple(str(v) for v in raw)
        elif isinstance(default, bool):
            values[key] = bool(raw)
        else:
            values[key] = type(default)(raw)
    return RuntimeConfig(**values)


def _worker_from_mapping(data: Mapping[str, Any]) -> WorkerConfig:
    """`worker:` (W4). Absent → the defaults, so W2/W3 configurations load unchanged."""
    defaults = WorkerConfig()
    values: dict[str, Any] = {}

    def walk(node: Any, path: tuple[str, ...]) -> None:
        if isinstance(node, Mapping):
            for key, child in node.items():
                walk(child, (*path, str(key)))
            return
        if path in WORKER_FIXED:
            if node != WORKER_FIXED[path]:
                raise ConfigError(f"worker.{'.'.join(path)} is fixed to {WORKER_FIXED[path]!r} "
                                  "(conflicts are never resolved automatically)")
            return
        if path not in WORKER_KEYS:
            raise ConfigError(f"unknown worker key worker.{'.'.join(path)}")
        name = WORKER_KEYS[path]
        default = getattr(defaults, name)
        if isinstance(default, bool):
            values[name] = _bool(node, f"worker.{'.'.join(path)}")
        elif isinstance(node, bool) or not isinstance(node, int):
            raise ConfigError(f"worker.{'.'.join(path)} must be an integer")
        else:
            values[name] = node
    walk(data, ())
    return WorkerConfig(**values)


def broker_from_mapping(data: Mapping[str, Any]) -> BrokerConfig:
    """`broker:` from the project-config YAML. Unknown keys are refused: credentials never belong here."""
    defaults = BrokerConfig()
    known = set(BrokerConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown broker keys: {sorted(unknown)} (credentials never belong here, only file paths)")
    values: dict[str, Any] = {}
    for key in known & set(data):
        default, raw = getattr(defaults, key), data[key]
        if key == "api_key_files":
            values[key] = {str(k): str(v) for k, v in dict(raw or {}).items()}
        else:
            values[key] = type(default)(raw)
    return BrokerConfig(**values)


def ignored_settings(config: "ProjectConfig") -> list[str]:
    """W1: values accepted so that existing (W2-W4) configurations keep loading, but without effect."""
    notes = []
    if config.runtime.agent_network:
        notes.append("runtime.agent_network: true has no effect: bwrap runner sandboxes never share the host "
                     "network (D-21); the native-cli backend is unsandboxed either way")
    for name, profile in sorted(config.providers.items()):
        for key in getattr(profile, "ignored_keys", ()):
            notes.append(f"providers.{name}.{key} has no effect: {IGNORED_PROFILE_KEYS[key]}")
    return notes


def _github_from_mapping(data: Mapping[str, Any]) -> GitHubConfig:
    defaults = GitHubConfig()
    known = set(GitHubConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown github keys: {sorted(unknown)} (tokens and endpoints never belong here)")
    values: dict[str, Any] = {}
    nested = {"project": _project_from_mapping, "intake": _intake_from_mapping, "publish": _publish_from_mapping,
              "planning": planning_from_mapping, "review": review_from_mapping, "repair": repair_from_mapping,
              "revision": revision_from_mapping, "merge": merge_from_mapping,
              "integration": integration_from_mapping}
    for key in known & set(data):
        default, raw = getattr(defaults, key), data[key]
        if key in nested:
            values[key] = nested[key](dict(raw or {}))
        else:
            values[key] = tuple(str(v) for v in raw) if isinstance(default, tuple) else type(default)(raw)
    return GitHubConfig(**values)


def _intake_from_mapping(data: Mapping[str, Any]) -> GitHubIntakeConfig:
    defaults = GitHubIntakeConfig()
    known = set(GitHubIntakeConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown github.intake keys: {sorted(unknown)} (tokens never belong here)")
    values: dict[str, Any] = {}
    for key in known & set(data):
        raw = data[key]
        if key == "role_gates":
            values[key] = {str(role): tuple(str(g) for g in (gates or ())) for role, gates in dict(raw or {}).items()}
        elif isinstance(getattr(defaults, key), bool):
            values[key] = _bool(raw, f"github.intake.{key}")
        elif isinstance(raw, bool) or not isinstance(raw, int):
            raise ConfigError(f"github.intake.{key} must be an integer")
        else:
            values[key] = raw
    return GitHubIntakeConfig(**values)


def _publish_from_mapping(data: Mapping[str, Any]) -> GitHubPublishConfig:
    """`github.publish` (W4.3.3): strict, like `github.intake`; absent → off."""
    defaults = GitHubPublishConfig()
    known = set(GitHubPublishConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown github.publish keys: {sorted(unknown)} (tokens and remotes never belong here)")
    values: dict[str, Any] = {}
    for key in known & set(data):
        raw = data[key]
        if isinstance(getattr(defaults, key), bool):
            values[key] = _bool(raw, f"github.publish.{key}")
        elif isinstance(raw, bool) or not isinstance(raw, int):
            raise ConfigError(f"github.publish.{key} must be an integer")
        else:
            values[key] = raw
    return GitHubPublishConfig(**values)


def planning_from_mapping(data: Mapping[str, Any]) -> GitHubPlanningConfig:
    """`github.planning` from YAML: strict, like `github.intake`; absent → off."""
    defaults = GitHubPlanningConfig()
    known = set(GitHubPlanningConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown github.planning keys: {sorted(unknown)} (tokens and API keys never belong here)")
    values: dict[str, Any] = {}
    for key in known & set(data):
        default, raw = getattr(defaults, key), data[key]
        if isinstance(default, bool):
            if not isinstance(raw, bool):
                raise ConfigError(f"github.planning.{key} must be true or false")
            values[key] = raw
        elif isinstance(default, tuple):
            if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
                raise ConfigError(f"github.planning.{key} must be a list of strings")
            values[key] = tuple(raw)
        elif isinstance(default, int):
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ConfigError(f"github.planning.{key} must be an integer")
            values[key] = raw
        else:
            if not isinstance(raw, str):
                raise ConfigError(f"github.planning.{key} must be a string")
            values[key] = raw
    return GitHubPlanningConfig(**values)


def review_from_mapping(data: Mapping[str, Any]) -> GitHubReviewConfig:
    """`github.review` from YAML: strict, like `github.planning`; absent → off."""
    defaults = GitHubReviewConfig()
    known = set(GitHubReviewConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown github.review keys: {sorted(unknown)} (tokens and API keys never belong here)")
    values: dict[str, Any] = {}
    for key in known & set(data):
        default, raw = getattr(defaults, key), data[key]
        if isinstance(default, bool):
            if not isinstance(raw, bool):
                raise ConfigError(f"github.review.{key} must be true or false")
        elif isinstance(default, int):
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ConfigError(f"github.review.{key} must be an integer")
        elif not isinstance(raw, str):
            raise ConfigError(f"github.review.{key} must be a string")
        values[key] = raw
    return GitHubReviewConfig(**values)


def repair_from_mapping(data: Mapping[str, Any]) -> GitHubRepairConfig:
    """`github.repair` from YAML: strict, like `github.review`; absent → off."""
    defaults = GitHubRepairConfig()
    known = set(GitHubRepairConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown github.repair keys: {sorted(unknown)} (tokens and API keys never belong here)")
    values: dict[str, Any] = {}
    for key in known & set(data):
        default, raw = getattr(defaults, key), data[key]
        if isinstance(default, bool):
            if not isinstance(raw, bool):
                raise ConfigError(f"github.repair.{key} must be true or false")
        elif isinstance(raw, bool) or not isinstance(raw, int):
            raise ConfigError(f"github.repair.{key} must be an integer")
        values[key] = raw
    return GitHubRepairConfig(**values)


def revision_from_mapping(data: Mapping[str, Any]) -> GitHubRevisionConfig:
    """`github.revision` from YAML: strict, like `github.repair`; absent → off."""
    unknown = set(data) - set(GitHubRevisionConfig.__dataclass_fields__)  # pylint: disable=no-member
    if unknown:
        raise ConfigError(f"unknown github.revision keys: {sorted(unknown)} (tokens and API keys never belong here)")
    if not isinstance(data.get("enabled", False), bool):
        raise ConfigError("github.revision.enabled must be true or false")
    limit = data.get("max_revisions", 1)
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ConfigError("github.revision.max_revisions must be an integer")
    return GitHubRevisionConfig(**data)


def merge_from_mapping(data: Mapping[str, Any]) -> GitHubMergeConfig:
    """`github.merge` from YAML: strict, like `github.revision`; absent → off."""
    unknown = set(data) - set(GitHubMergeConfig.__dataclass_fields__)  # pylint: disable=no-member
    if unknown:
        raise ConfigError(f"unknown github.merge keys: {sorted(unknown)} (the target branch is fixed; tokens and keys "
                          "never belong here)")
    values = dict(data)
    if not isinstance(values.get("enabled", False), bool):
        raise ConfigError("github.merge.enabled must be true or false")
    interval = values.get("poll_interval_seconds", 60)
    if isinstance(interval, bool) or not isinstance(interval, int):
        raise ConfigError("github.merge.poll_interval_seconds must be an integer")
    if not isinstance(values.get("authorizations", ""), str):
        raise ConfigError("github.merge.authorizations must be an absolute directory path")
    names = values.get("required_checks") or ()
    if not isinstance(names, (list, tuple)) or not all(isinstance(name, str) for name in names):
        raise ConfigError("github.merge.required_checks must be a list of check names")
    return GitHubMergeConfig(**{**values, "required_checks": tuple(names)})


def _project_from_mapping(data: Mapping[str, Any]) -> GitHubProjectConfig:
    defaults = GitHubProjectConfig()
    known = set(GitHubProjectConfig.__dataclass_fields__)  # pylint: disable=no-member
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown github.project keys: {sorted(unknown)} (tokens never belong here)")
    values: dict[str, Any] = {}
    for key in known & set(data):
        default, raw = getattr(defaults, key), data[key]
        if key == "protected_numbers":
            values[key] = tuple(int(v) for v in raw)
        elif isinstance(default, Mapping):
            values[key] = {str(k): str(v) for k, v in dict(raw).items()}
        elif isinstance(default, bool):
            if not isinstance(raw, bool):
                raise ConfigError(f"github.project.{key} must be true or false")
            values[key] = raw
        else:
            values[key] = type(default)(raw)
    return GitHubProjectConfig(**values)


def load_config(path: Path) -> ProjectConfig:
    """Load a project configuration from YAML. Requires PyYAML."""
    try:
        import yaml  # pylint: disable=import-outside-toplevel
    except ImportError as exc:  # pragma: no cover - PyYAML is installed in the project venv
        raise ConfigError("PyYAML is required to load a YAML configuration") from exc
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read configuration {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"configuration {path} must be a mapping")
    return config_from_mapping(data)
