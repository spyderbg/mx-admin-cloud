"""Issue #104 (B1): the verified subscription scope — identity from the CLI's own `auth status` answer (the schema
the operator verified on the production CLI, redacted, 2026-12-06), the protected local key, the persisted scope id,
the activation rule (no agent tool may reach the shared state) and the preliminary identity cache. No model, no CLI
login: the answers below are made up; the fake `claude` prints one of them.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import dataclasses
import json
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml

from feature_coordinator.config import ProjectConfig, config_from_mapping, default_config
from feature_coordinator.errors import ConfigError, StateDirError
from feature_coordinator.native_backend import SubscriptionCheck, _claude_status, check_subscription
from feature_coordinator.providers import ProviderKind
from feature_coordinator.store import StateStore
from feature_coordinator.subscription_ledger import load_key, scope_for
from feature_coordinator.subscription_scope import (
    KEY_BYTES, IdentityCache, account_identity, activation_problem, directory, identity_problem, redacted, scope_id,
    valid_scope,
)

from fc_helpers import EXAMPLE_CONFIG

ORG = "11111111-2222-3333-4444-555555555555"
STATUS: dict[str, Any] = {  # every field of the verified schema, made-up values
    "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "analyticsDisabled": False,
    "projectsDirectory": "/home/someone/.claude/projects", "configDirectory": "/home/someone/.claude",
    "loginExpiresAt": "2026-12-31T00:00:00Z", "consoleProfileSignInOffered": False,
    "email": "Someone@Example.invalid", "orgId": ORG, "orgName": "Some Org", "subscriptionType": "max",
    "storedClaudeAiLogin": True, "planTier": "max_5x", "storedLoginOrganizationUuid": ORG}


def status(**changes: Any) -> dict[str, Any]:
    data = dict(STATUS)
    for key, value in changes.items():
        if value is ...:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def shared(config: ProjectConfig, *, backend: str = "native-cli", hardening: bool = True,
           shell: str = "disabled", **worker: Any) -> ProjectConfig:
    runtime = dataclasses.replace(config.runtime, execution_backend=backend, native_hardening=dataclasses.replace(
        config.runtime.native_hardening, enabled=hardening, claude_shell=shell))
    return dataclasses.replace(config, runtime=runtime,
                               worker=dataclasses.replace(config.worker, **{"subscription_shared": True, **worker}))


# -- 1. identity -------------------------------------------------------------------------------------------------------

def test_the_verified_schema_establishes_an_account_identity() -> None:
    identity = account_identity(STATUS)
    assert identity and len(identity) == 64 and all(c in "0123456789abcdef" for c in identity)
    assert identity_problem(STATUS) == ""
    assert account_identity(status(email="  someone@EXAMPLE.invalid ")) == identity  # one address, normalized
    assert "someone" not in identity and ORG.replace("-", "") not in identity


@pytest.mark.parametrize("field,value", [
    ("orgName", "Renamed"), ("subscriptionType", "pro"), ("planTier", "pro"), ("configDirectory", "/elsewhere"),
    ("projectsDirectory", "/elsewhere/p"), ("loginExpiresAt", "2027-01-01T00:00:00Z"), ("analyticsDisabled", True),
    ("consoleProfileSignInOffered", True), ("storedClaudeAiLogin", False)])
def test_fields_that_do_not_name_the_account_do_not_change_it(field: str, value: Any) -> None:
    assert account_identity(status(**{field: value})) == account_identity(STATUS)


@pytest.mark.parametrize("changes", [
    {"email": "other@example.invalid"}, {"orgId": "99999999-2222-3333-4444-555555555555"},
    {"storedLoginOrganizationUuid": "99999999-2222-3333-4444-555555555555"}, {"storedLoginOrganizationUuid": ...}])
def test_another_account_or_subscription_context_is_another_identity(changes: dict[str, Any]) -> None:
    other = account_identity(status(**changes))
    assert other and other != account_identity(STATUS)


@pytest.mark.parametrize("changes,why", [
    ({"email": ...}, "email"), ({"email": ""}, "email"), ({"email": "a@b@c"}, "email"), ({"email": "a b@c"}, "email"),
    ({"email": 7}, "email"), ({"orgId": ...}, "organization"), ({"orgId": ""}, "organization"),
    ({"orgId": "has space"}, "organization"), ({"storedLoginOrganizationUuid": 5}, "storedLoginOrganizationUuid"),
    ({"loggedIn": False}, "loggedIn"), ({"authMethod": "console"}, "authMethod"),
    ({"authMethod": "api_key"}, "authMethod"), ({"apiProvider": "bedrock"}, "apiProvider"),
    ({"apiProvider": "vertex"}, "apiProvider")])
def test_no_identity_without_a_verified_account_and_context(changes: dict[str, Any], why: str) -> None:
    assert account_identity(status(**changes)) is None
    assert why in identity_problem(status(**changes))
    assert "someone" not in identity_problem(status(**changes)).lower()  # never quotes a value


def test_an_organization_alone_is_never_an_identity() -> None:
    assert account_identity({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "orgId": ORG,
                             "storedLoginOrganizationUuid": ORG, "orgName": "Some Org"}) is None
    assert account_identity("not a mapping") is None


def test_the_subscription_check_carries_the_identity_in_memory_only() -> None:
    check = _claude_status(STATUS)
    assert check.ok and check.identity == account_identity(STATUS)
    assert check.identity not in repr(check) and "identity" not in repr(check)
    assert check == SubscriptionCheck(True, "claude.ai subscription (max)")  # comparisons are unchanged
    no_org = _claude_status(status(orgId=...))
    assert no_org.ok and no_org.identity == ""  # still the subscription (accepted as before), but no scope
    assert _claude_status(status(authMethod="api_key")).identity == ""


def test_check_subscription_reads_the_identity_from_the_cli_answer(tmp_path: Path) -> None:
    fake = tmp_path / "claude"
    fake.write_text(f"#!/bin/sh\necho '{json.dumps(STATUS)}'\n", encoding="utf-8")
    fake.chmod(0o700)
    check = check_subscription(ProviderKind.CLAUDE_CODE, str(fake), {"PATH": "/usr/bin:/bin"})
    assert check.ok and check.identity == account_identity(STATUS)


# -- 2. the protected local key and the scope id -----------------------------------------------------------------------

def test_the_key_is_created_once_private_and_never_replaced(store: StateStore) -> None:
    assert load_key(store, create=False) is None and not directory(store.root).exists()  # read-only creates nothing
    key = load_key(store, create=True)
    path = directory(store.root) / "scope.key"
    assert key is not None and len(key) == KEY_BYTES
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(directory(store.root).stat().st_mode) == 0o700
    assert load_key(store, create=True) == key and load_key(store, create=False) == key


@pytest.mark.parametrize("damage", ["mode", "size", "link", "dir-mode"])
def test_an_unsafe_key_fails_closed(store: StateStore, tmp_path: Path, damage: str) -> None:
    load_key(store, create=True)
    path = directory(store.root) / "scope.key"
    if damage == "mode":
        path.chmod(0o644)
    elif damage == "size":
        path.write_bytes(b"x" * (KEY_BYTES - 1))
    elif damage == "link":
        target = tmp_path / "elsewhere.key"
        target.write_bytes(path.read_bytes())  # the same key elsewhere: refused as a link, not by its fingerprint
        target.chmod(0o600)
        path.unlink()
        path.symlink_to(target)
    else:
        directory(store.root).chmod(0o770)
    for create in (False, True):
        with pytest.raises(StateDirError):
            load_key(store, create=create)


def test_scope_ids_are_keyed_redacted_and_bound_to_the_identity(store: StateStore) -> None:
    identity = account_identity(STATUS)
    scope = scope_for(store, identity)
    assert scope is not None and valid_scope(scope) and scope.startswith("cc1-") and len(scope) == 28
    assert scope_for(store, identity) == scope  # stable
    assert scope_for(store, account_identity(status(email="other@example.invalid"))) != scope
    assert scope_id(b"k" * KEY_BYTES, identity) != scope  # another key, another id: the identity is not readable
    assert identity[:24] not in scope and redacted(scope) == f"claude-code #{scope[4:12]}"
    assert scope_for(store, None) is None and redacted("nonsense") == "claude-code #?"
    assert not valid_scope("cc1-XYZ") and not valid_scope(None)


def test_a_read_only_scope_lookup_never_creates_the_key(store: StateStore) -> None:
    assert scope_for(store, account_identity(STATUS), create=False) is None
    assert not directory(store.root).exists()


# -- 3. activation: an explicit opt-in under the existing trust model -------------------------------------------------

def test_shared_availability_is_off_by_default(config: ProjectConfig) -> None:
    assert config.worker.subscription_shared is False
    assert "shared is false" in activation_problem(config)


@pytest.mark.parametrize("backend,hardening,shell", [
    ("native-cli", False, "disabled"),   # production today: native-cli, native hardening off (operator decision)
    ("native-cli", True, "disabled"), ("native-cli", True, "sandboxed"), ("bwrap", False, "disabled")])
def test_it_is_active_when_explicitly_enabled_whatever_the_backend(config: ProjectConfig, backend: str,
                                                                   hardening: bool, shell: str) -> None:
    enabled = shared(config, backend=backend, hardening=hardening, shell=shell)
    assert activation_problem(enabled) == ""
    assert enabled.runtime.native_hardening.enabled is hardening    # nothing about the agents' permissions changes
    assert enabled.runtime.role_commands == config.runtime.role_commands


def test_it_needs_the_subscription_retry_policy(config: ProjectConfig) -> None:
    assert "worker.retry.enabled" in activation_problem(shared(config, hardening=False, retry_enabled=False))
    assert "worker.retry.enabled" in activation_problem(shared(config, hardening=False, subscription_enabled=False))


def test_the_configuration_key_is_strict_and_optional() -> None:
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    assert config_from_mapping(data) == default_config()  # an existing configuration without the key loads as before
    data["worker"]["retry"]["subscription"]["shared"] = True
    assert config_from_mapping(data).worker.subscription_shared is True
    data["worker"]["retry"]["subscription"]["shared"] = "yes"
    with pytest.raises(ConfigError):
        config_from_mapping(data)


# -- 4. preliminary checks (D14) ---------------------------------------------------------------------------------------

def test_the_identity_cache_serves_preliminary_checks_within_its_ttl() -> None:
    now, calls = [1000.0], []

    def probe() -> str | None:
        calls.append(now[0])
        return f"identity-{len(calls)}"
    cache = IdentityCache(ttl=600.0, clock=lambda: now[0])
    assert cache.get("claude", probe) == "identity-1" and cache.get("claude", probe) == "identity-1"
    now[0] += 599.0
    assert cache.get("claude", probe) == "identity-1" and len(calls) == 1
    now[0] += 1.0
    assert cache.get("claude", probe) == "identity-2" and len(calls) == 2  # expired: probed again
    cache.put("claude", "fresh-from-the-launch-boundary")
    assert cache.get("claude", probe) == "fresh-from-the-launch-boundary"
    assert cache.get("other", lambda: None) is None and cache.get("other", probe) is None  # None is cached too
    cache.forget()
    assert cache.get("other", probe) == "identity-3"
