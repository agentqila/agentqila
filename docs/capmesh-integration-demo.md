# CapMesh integration demo transcript

Produced by `python scripts/capmesh_cc_demo.py --transcript docs/capmesh-integration-demo.md` (real `capmesh-serve` and `capmesh` CLI, a throwaway shared-mode dashboard, a scratch database). Ports, paths and timings vary per run.

```text
# CapMesh -> AgentQila end-to-end demo

## (a) CapMesh registry
capmesh-serve on 127.0.0.1:<ephemeral>, file store in a temp directory, approvals required
  ok    approver key (bob) and AgentQila reader key minted to files

## (b) publish and approve with a second identity
  ok    published security/code-review 1.0.0: pending_approval
  ok    published security/scanner 1.0.0: pending_approval
  ok    bob approved code-review
  ok    bob approved scanner
  ok    approval queue readable

## (c) AgentQila (shared mode, scratch database)
scratch database cc_cmi_demo: catalog Capabilities > namespace Security, department Security, workspace secops, application 'Support bot'
dashboard on 127.0.0.1:8745, signed in as demo-admin (org admin)

## (d) configure, sync, grant, decide
  ok    registry saved with a file: token reference (no token value)
  ok    sync: mode snapshot, generation 4, mapped 2
  asset cm_f004be27dd2cd94bc825143eb68b632d  skill      code-review  1.0.0  active  eval {"score": 0.7, "outcome": "pass", "evaluators": 3, "last_run_at": 1794826204}
  asset cm_3fb92b49c64542a85098364df3319acc  mcp_server scanner      1.0.0  active  eval {"score": 0.7, "outcome": "pass", "evaluators": 3, "last_run_at": 1794826204}
  ok    scanner is an mcp_server asset cm_...
  ok    use list (enforce): mcp_server:scanner granted to the application
  ok    tool gate mcp__scanner__scan -> allow

## suspend in CapMesh
  ok    capmesh suspend acme/security/scanner:1.0.0
  ok    tool gate (enforce) -> deny capability_suspended
  ok    tool gate (observe) -> deny capability_suspended (a kill switch is never observed)
  ok    within one generation: 4 -> 5 (suspend-to-deny 2988 ms incl. CLI; deny observed after 2708 ms)
  ok    dashboard: scanner suspended, used by 1 application
  ok    application use-list tab: 'suspended in CapMesh' badge

## reinstate
  ok    capmesh eval run (reinstatement needs a passing evaluation)
  ok    capmesh reinstate (bob, an approver)
  ok    tool gate -> allow
  ok    status: fresh, breaker closed, generation 6

RESULT: all checks passed
```
