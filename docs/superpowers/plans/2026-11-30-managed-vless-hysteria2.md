# Managed VLESS/Hysteria2 Implementation Plan

> Execution: inline in the existing session using executing-plans; no agents or branches.

**Goal:** Create working personal VLESS/REALITY and Hysteria2 access from LaneDeck's chat, including installation and revocation.

**Architecture:** Extend SQLite desired-state/retry handling with direct protocol memberships. A separate manager renders and applies isolated public Xray services; a bounded provisioning helper installs verified binaries and manages IP certificates. Keep existing rooms/BondMux unchanged.

**Tech stack:** Python 3.11+, SQLite, aiogram, Xray 26.11.9, Certbot >=5.4, systemd.

**Spec:** ../specs/2026-11-30-managed-vless-hysteria2-design.md

## Constraints and review focus

- One existing master; no SSH, agents or MultiLane UI changes.
- No Mini App, no imported external credentials; bot provisions its own services.
- Never expose a shared internal BondMux UUID as a public credential.
- Revocation must survive failed application/restart; no false success or ready export.
- No unauthenticated Hysteria listener when the last user is removed.
- CA certificates verified by clients; no insecure fallback.
- TCP/UDP conflicts, ACME failures and failed systemctl must preserve retryable state.
- Existing keys and room-only subscriptions survive migration.
- Duplicate requests preserve credentials; changing one protocol does not restart others.

## Task 1 — durable direct access and subscriptions

Files: models.py, store.py, subscriptions.py, tests/test_direct_store.py, tests/test_subscriptions.py.

- [x] Write failing tests for direct-only access, distinct credentials, durable revision queue, revoke/restart and mixed export.
- [x] Run tests and confirm missing behavior.
- [x] Add DirectAccess, access/state/stats tables, atomic create/change/revoke, revision compare-and-set and persisted server settings.
- [x] Extend render with optional direct URI entries; preserve existing room output.
- [x] Run new and existing store/subscription/service tests.

## Task 2 — provisioning and public services

Files: direct.py, provision.py, tests/test_direct.py, tests/test_provision.py.

- [x] Write failing tests for authenticated configs, URI credentials, certificate validation, safe download checksum and empty-user shutdown.
- [x] Implement host validation and bounded provisioning: official pinned Xray, private key generation, managed Certbot, certificate renewal timer, owned firewall rules.
- [x] Implement protocol-specific configuration validation, atomic write, isolated service restart/stop and loopback statistics.
- [x] Verify configs with the real local Xray and run tests for failure/retry, version and service arguments.

## Task 3 — service lifecycle and consistent exports

Files: service.py, __main__.py, tests/test_service.py, tests/test_direct_service.py.

- [x] Write failing tests for direct-only creation, no export during failed apply, partial revoke, restart retry and stats epochs.
- [x] Extend create_key/replace_key_access, reconcile direct desired state, poll protocol traffic and combine totals.
- [x] Ensure ZIP includes direct-only keys; owner settings/ACME acceptance persist in SQLite.
- [x] Run service/subscription suite.

## Task 4 — chat controls and installation lifecycle

Files: telegram.py, install.sh, uninstall.sh, README.md, tests/test_telegram.py, tests/test_uninstall.py.

- [x] Write failing chat tests for protocol toggles, direct-only key, host/CA setup, edit/revoke and stale callbacks.
- [x] Add protocol toggles to existing key picker, one-time server address/CA setup, pending/errors and server setup controls.
- [x] Include new helper in normal curl upgrades; uninstall all owned public services, timer, credentials and firewall rules.
- [x] Document ports, certificate renewal, brief reconnects and actual verification limitations.
- [x] Run all tests, bash -n, compileall, diff --check and native Xray checks; self-review security and crash cases.
- [x] Commit only feature files after checks; report any network/socket limitations honestly.

## Verification record

105 tests passed, 8 subtests passed. Three network tests were skipped because the execution environment forbids local sockets. Native Xray configuration validation passed; Ruff, Python 3.11 syntax, bash syntax and git diff checks passed. Live systemd provisioning, public ACME issuance/renewal and real traffic on a VDS remain unverified; no SSH or deployment was performed.
