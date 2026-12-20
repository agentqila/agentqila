# Roles

## Built-in roles

Every dashboard route declares one permission; a route without one is refused for everyone. Accounts are created by an
admin.

| Role | In practice |
|---|---|
| `viewer` | Metrics, runs, costs and guard status; no stored text |
| `operator` | Also stored text and transcripts, the playground, datasets, annotations, and stopping a run |
| `admin` | Also settings, rules, channels, purge, users, the audit log, restoring originals |
| `custodian` | Approves and releases requests to re-identify a pseudonymised person; an admin is not a custodian |
| `pusher` | Not an account: the push token a proxy uses |

The dashboard asks the Rust core whether a role may do an action and never compares role names itself.

Delegated roles exist in shared mode: department admin, application owner, auditor and workspace admin. They hold
authority only inside their scope and never reach stored content by role alone.

## Role-based views

!!! note "Off by default, shared mode"
    Role views are behind `CC_ROLE_VIEWS` and need shared mode. With the flag off the experience is unchanged.

With the flag on, a custom role carries a list of permissions, an experience profile (landing page, density, pinned
pages) and an owner node. The five built-in roles become presets that expand to today's permission sets.

- Roles are versioned: history and revert. A role in use is archived rather than deleted. Every change shows its diff
  and who is affected before you save.
- Enforcement is server-first. A restricted person gets 403 `capability_required`, `aggregate_only` or
  `preview_read_only`; resources outside their scope stay 404.
- **Preview as role** lets someone holding `roles.manage` see the dashboard as a role would, read-only and audited.
- Access control itself does not change: views change what is shown, the core still decides what is allowed.

Turning the flag off restores the old experience with no data change. Details are in `docs/enterprise/ROLES.md` in the
repository.
