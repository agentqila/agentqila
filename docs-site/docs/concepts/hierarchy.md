# Hierarchy

Work in a shared install is organised in five levels:

```text
Organization
  Department
    Workspace
      Application
        Agent
```

| Level | What it is | What it is for |
|---|---|---|
| **Organization** | The whole install and its admins | Org-wide settings, identity (single sign-on), the audit log, privacy floor |
| **Department** | A group of workspaces, such as Finance or Support | Default policy for everything below it, such as the evaluation policy |
| **Workspace** | A team's space: members, tokens, runs, budget, tools | The unit of isolation and of budgets. A run, token or workspace you cannot see answers 404, exactly like one that does not exist |
| **Application** | One registered program in a workspace, one registration per environment (`production`, `staging`) | Attribution: which program made these runs. Carries a connection profile (for example `embedded_sdk`, `claude_code`, `codex`) |
| **Agent** | One agent of an application, reported by the embedded SDK or recognised from traffic | Per-agent status, tool governance and evaluation |

## How policy flows down

Policy is inherited from the top and children may only be stricter:

- An evaluation policy set on a department applies to every workspace, application and agent under it. A child may lower
  sampling and spend but may not loosen a required threshold.
- A workspace may choose a stricter [privacy mode](privacy-modes.md) than the organization's floor, never a looser one.

Departments organise and budget work but are not a security boundary: **workspaces are**. Access decisions are made in
the Rust core and the dashboard only asks it.

## Catalogs and namespaces

Beside the hierarchy, a shared install keeps a catalog of what teams can use (tools, MCP servers, agents) as
Organization > Catalog > Namespace > Asset. A workspace sees the catalogs bound to it and, inside them, what its grants
allow.

## In local mode

A local install has one organization and one implicit workspace, with no sign-in beyond the single admin account. See
[Local and shared mode](install-modes.md).
