// Why each page matters: one sentence on what it tells you, one on when to open it. Shown behind the (i) next to the
// page name in the breadcrumb (components/ds/Breadcrumbs). Keyed by the path without the /w/<workspace> prefix.
// Plain statements about what the page does; never a promise about the data on it.

const P = (why, when) => ({ why, when })

export const PAGE_WHY = {
  '/': P('The one-screen health of your agents: spend, savings, safety and what needs attention.', 'Start here each day.'),
  '/runs': P('Every piece of agent work as a list. A run is the unit everything else traces back to.', 'To find a run, then open its detail.'),
  '/runs/heatmap': P('Runs laid out over time so busy, slow, costly or failing stretches stand out at a glance.', 'To spot when a problem started, then click into the runs.'),
  '/topology': P('The shape of one run: which agents, subagents, tools and models called which, and how they connect.', 'To see how a run actually executed, or why it fanned out.'),
  '/guard': P('The rules that watch every request and can warn, block or only record. This is where safety is configured and where stopped runs are resumed.', 'When you want to change what is allowed, or check what a rule did.'),
  '/traces': P('The step-by-step record of requests and tool calls, with timing.', 'To debug one slow or failing call.'),
  '/quality': P('Scored checks of agent behaviour against what you expect.', 'Before and after changing a prompt, model or rule.'),
  '/offline-eval': P('Tests you run before a change ships: datasets, safety probes, reviewed test cases, and two setups or runs compared side by side.', 'Before changing a prompt, model or rule, to check it with evidence instead of waiting for live traffic.'),
  '/evaluation': P('Scored checks of agent behaviour against what you expect.', 'Before and after changing a prompt, model or rule.'),
  '/compression': P('How many tokens the compiler removed from prompts, by strategy, and what it cost or saved.', 'To confirm compression is paying off and not hurting results, and to see where the techniques tested offline would apply to your own traffic.'),
  '/reliability': P('Errors, retries and failed calls: how dependable the runs were.', 'When agents seem flaky or slow.'),
  '/security': P('What the safety checks found in traffic: personal data, secrets and attacks, and what was done about them.', 'For a safety review or after an alert.'),
  '/budget': P('Spend against the limits you set, so a run-away agent is caught before the bill is.', 'To check headroom or set a limit.'),
  '/ab-tests': P('Two setups run side by side, compared on cost and results.', 'To decide between two prompts, models or settings with evidence.'),
  '/playground': P('Try a prompt through the compiler and see the effect on tokens.', 'To experiment without touching real traffic.'),
  '/datasets': P('Saved sets of inputs used to test and compare.', 'To repeat a test the same way each time.'),
  '/debugger': P('Step through a live request as the proxy handles it.', 'To see exactly what a rule or the compiler did to one request.'),
  '/debug': P('Requests the proxy is holding at breakpoints, with continue, step, reject and stop-with-checkpoint. Only exists while the proxy runs with debug mode on.', 'To inspect or steer a live request on a development workspace.'),
  '/debug/setup': P('What debug mode is, what it does to live requests, who may use it, the current state and the exact steps to switch it on.', 'Before you first use debug mode, or when the Debug page is missing from the menu.'),
  '/incidents': P('Measures that moved far from their own history, grouped into incidents with the evidence, so a person can acknowledge or resolve each one. The detector is off until you switch it on.', 'When a cost, speed or cache figure looks off, or after an alert; also to review one run by hand.'),
  '/ab-compare': P('Two runs compared side by side.', 'To see what changed between a good run and a bad one.'),
  '/dictionary': P('The terms and fields used across the product, defined once.', 'When a word or figure is unclear.'),
  '/lineage': P('Where the data in a prompt came from, how it was handled (passed, compressed, redacted, blocked) and what reached the model.', 'For an audit, or when you must know whether sensitive data reached the model.'),
  '/compliance': P('Evidence for reviewers: what was recorded, protected and retained.', 'For an audit or a policy question.'),
  '/changes': P('Who changed which setting, and when.', 'To find out why behaviour changed.'),
  '/anomalies': P('Runs and figures that look unusual compared with the usual pattern.', 'To catch problems nobody wrote a rule for.'),
  '/rogue': P('An agent flagged as acting outside its normal behaviour, with the evidence.', 'When an agent is suspected of misbehaving.'),
  '/alerts': P('Notifications that fired, so nothing important is missed.', 'To see what needs a response.'),
  '/insights': P('Suggestions drawn from your own runs: where to save tokens, fix errors or tighten rules.', 'When you want the next best improvement.'),
  '/analytics': P('Per-agent figures: cost, calls, speed and outcomes.', 'To compare agents or find the costly one.'),
  '/tool-decisions': P('What happened to each tool an agent asked to use: approved, refused by the user, a rule or a hook, or run and failed.', 'To see which tools are blocked often, or whether a rule is too strict.'),
  '/connect': P('How to put an agent behind this install: the address to give it, snippets to copy, and a check that shows when its first request arrives.', 'When you connect a new agent or framework, or a connected one shows no traffic.'),
  '/approvals': P('Requests to register an agent, tool or server, who may approve each one, the rule that applies and the full history, so nothing is registered without the right person agreeing.', 'When you submitted something and wait, or when you are an approver and a request needs your decision.'),
  '/attachments': P('Files agents sent to the model and how often the same file went again, with estimated tokens.', 'To spot files resent on every request.'),
  '/projects': P('The projects of this workspace: who is in each, which catalogs it uses and how many runs it holds.', 'To add a team to a project, or to see which projects you belong to.'),
  '/finsecops': P('Cost, security and operations in one view for the people who own all three.', 'For a periodic review across teams.'),
  '/context-analytics': P('What fills the context window and how much of it is waste.', 'To cut prompt size without losing information.'),
  '/settings': P('How this install is set up.', 'To change or check the setup.'),
  '/settings/configuration': P('The active configuration and where each value comes from.', 'To confirm what the proxy is really using.'),
  '/settings/incident-detector': P('Whether the incident detector is on, how often it checks, and where it sends an alert.', 'To turn the detector on, or to change where its alerts go.'),
  '/settings/evaluation': P('The judging ceiling and the evaluation limits of this install.', 'Before you turn judging on, or when evaluation costs more than expected.'),
  '/settings/telemetry': P('Where run data is exported, and what is left out.', 'To connect an observability tool or check what leaves.'),
  '/settings/telemetry/schema': P('Which fields leave this install, and how each one is changed first.', 'To pseudonymise, mask or leave out fields before export, per client or person.'),
  '/settings/telemetry/me': P('Your own telemetry choices: what of your runs leaves this install, within what the organization allows.', 'To check or change what is exported about you.'),
  '/settings/privacy/custody': P('Requests to link a pseudonym back to a person, and who approved them.', 'To ask for re-identification, or to approve a request as a custodian.'),
  '/settings/privacy': P('Whether content is stored and how it is protected at rest.', 'To set the privacy level for stored content.'),
  '/context-catalog': P('The tree of org, catalog, namespace and assets, with who may do what at each level.', 'To see or change who can reach a tool, agent or source.'),
  '/admin': P('Administration of users, namespaces, grants and budgets.', 'To manage access.'),
  '/admin/users': P('The people and their roles.', 'To add someone or change what they can do.'),
  '/admin/namespaces': P('Team areas inside a catalog.', 'To create or review a team area.'),
  '/admin/grants': P('Who is allowed which action on which part of the tree.', 'To give, review or remove access.'),
  '/admin/budgets': P('Spending limits per area.', 'To cap or raise spend.'),
  '/admin/audit': P('A record of administrative actions.', 'To review who did what.'),
  // Tab paths of the merged pages (page-consolidation plan): each tab keeps the (i) text of the page it came from.
  '/incidents/feed': P('Runs and figures that look unusual compared with the usual pattern.', 'To catch problems nobody wrote a rule for.'),
  '/incidents/agent': P('An agent flagged as acting outside its normal behaviour, with the evidence.', 'When an agent is suspected of misbehaving.'),
  '/incidents/:incidentId': P('One incident: the flagged run, what guard did in it, which agents and tools it touched, and the steps to take.', 'When a run was flagged and someone has to look.'),
  '/debug/step': P('Step through a live request as the proxy handles it.', 'To see exactly what a rule or the compiler did to one request.'),
  '/connect/applications': P('The applications connected to this workspace, whether each is proxied or embedded, and which agents and access grants they have.', 'When onboarding an application, or checking that its agents have connected.'),
  '/connect/playground': P('Try a prompt through the compiler and see the effect on tokens.', 'To experiment without touching real traffic.'),
  '/connect/first-agent': P('A guided way to connect one agent: save a provider key, create a token, copy the settings, and see the first request arrive.', 'When you set up your first agent.'),
  '/settings/dictionary': P('The terms and fields used across the product, defined once.', 'When a word or figure is unclear.'),
  '/connect/sources': P('Where the data on these pages comes from, and whether each place (the proxy, embedded hosts, gateways, export) is reporting.', 'When a page says "No data available", or after you connect an agent.'),
  '/connect/routing': P('Which client profile each agent (Claude Code, Codex, others) gets, what each profile enforces, and where its requests go upstream. Add, edit, validate and test client profiles and upstreams here. Saved upstream changes require a proxy restart; inspect runtime-loaded status before treating them as active.', 'When an agent is compressed, stored or routed differently than you expect, or to give a new agent its own profile.'),
  '/runs/topology':P('The shape of one run: which agents, subagents, tools and models called which, and how they connect.', 'To see how a run actually executed, or why it fanned out.'),
  '/runs/lineage': P('Where the data in a prompt came from, how it was handled (passed, compressed, redacted, blocked) and what reached the model.', 'For an audit, or when you must know whether sensitive data reached the model.'),
  '/runs/traces': P('The step-by-step record of requests and tool calls, with timing, for all runs.', 'To debug one slow or failing call.'),
  '/runs/explore': P('Views of a run that answer a different question: the call-level traces, the execution trace, the agents and their handoffs, and the context window. Each card says what it answers and opens it.', 'When the List and the run page do not show the side of a run you need.'),
  '/runs/compare': P('Two runs side by side: status, cost, tokens, cache and guard figures with the change from one to the other, the pipeline stages, the calls in order and, where stored text may be shown, a diff of the conversation.', 'To see what changed between a good run and a bad one, or before and after a setting, a model or a rule changed.'),
  '/runs/:runId': P('One run: what it cost, how long it took, which sub-agents and tools it used, and the run it traces back to.', 'To find where a run came from, what it cost and what to do next.'),
  '/cost': P('How many tokens the compiler removed from prompts, by strategy, and what it cost or saved.', 'To confirm compression is paying off and not hurting results, and to see where the techniques tested offline would apply to your own traffic.'),
  '/cost/savings': P('How many tokens the compiler removed from prompts, by strategy, and what it cost or saved.', 'To confirm compression is paying off and not hurting results, and to see where the techniques tested offline would apply to your own traffic.'),
  '/cost/overview': P('How many tokens the compiler removed from prompts, by strategy, and what it cost or saved.', 'To confirm compression is paying off and not hurting results, and to see where the techniques tested offline would apply to your own traffic.'),
  '/cost/limits': P('Spend against the limits you set, so a run-away agent is caught before the bill is.', 'To check headroom or set a limit.'),
  '/cost/agents': P('Per-agent figures: cost, calls, speed and outcomes.', 'To compare agents or find the costly one.'),
  '/cost/models': P('Per-model figures: spend, speed, caching and reliability of each model that answered a call.', 'To compare models, find the costly or slow one, or spot a model with no price.'),
  '/cost/combined': P('Cost, security and operations in one view for the people who own all three.', 'For a periodic review across teams.'),
  '/governance/pilot-report': P('What a pilot saved and would have refused in observe mode: tokens, estimated cost, would-be denials, secrets caught.', 'Before you switch a team from observe to enforce, to show the value.'),
  '/governance/coverage': P('What share of your model calls went through governance, per application, and which did not.', 'To find applications that bypass governance, or to check that a fix worked.'),
  '/settings/audit': P('Who changed which setting, and when.', 'To find out why behaviour changed.'),
  '/settings/audit/changes': P('Who changed which setting, and when.', 'To find out why behaviour changed.'),
  '/settings/audit/compliance': P('Evidence for reviewers: what was recorded, protected and retained.', 'For an audit or a policy question.'),
  '/settings/audit/admin': P('A record of administrative actions.', 'To review who did what.'),
  '/guard/approvals': P('Requests to register an agent, tool or server, who may approve each one, the rule that applies and the full history, so nothing is registered without the right person agreeing.', 'When you submitted something and wait, or when you are an approver and a request needs your decision.'),
  '/guard/security': P('What the safety checks found in traffic: personal data, secrets and attacks, and what was done about them.', 'For a safety review or after an alert.'),
  '/guard/alerts': P('Notifications that fired, so nothing important is missed.', 'To see what needs a response.'),
  '/guard/tools': P('What happened to each tool an agent asked to use: approved, refused by the user, a rule or a hook, or run and failed.', 'To see which tools are blocked often, or whether a rule is too strict.'),
  '/guard/attachments': P('Files agents sent to the model and how often the same file went again, with estimated tokens.', 'To spot files resent on every request.'),
  '/quality/dashboard': P('What is observed in real runs: scored runs, typical score, failures and flagged agents.', 'When you want to know if quality is holding right now.'),
  '/offline-eval/overview': P('Whether your agent or RAG system still answers well: golden datasets, scored runs, how far to trust the judge, and sampled production quality, in one place.', 'Before you change a prompt, model or config, and again after, or when you want to know if evaluation is set up at all.'),
  '/quality/results': P('Scored checks of agent behaviour against what you expect.', 'Before and after changing a prompt, model or rule.'),
  '/quality/checks': P('How good the agent outputs were, from the checks recorded for them.', 'To see if a change made results better or worse.'),
  '/quality/reliability': P('Errors, retries and failed calls: how dependable the runs were.', 'When agents seem flaky or slow.'),
  '/offline-eval/setups': P('Two setups run side by side, compared on cost and results.', 'To decide between two prompts, models or settings with evidence.'),
  '/offline-eval/runs': P('Two runs compared side by side.', 'To see what changed between a good run and a bad one.'),
  '/offline-eval/datasets': P('Saved sets of inputs used to test and compare.', 'To repeat a test the same way each time.'),
  '/offline-eval/review': P('Draft test cases waiting for a person to accept, edit or reject them, and how well reviewers agree.', 'To turn drafts into trusted test cases, or to check that reviewers judge alike.'),
  '/offline-eval/probes': P('A fixed set of harmless safety probes run against your own agent.', 'To check that it resists hidden instructions, keeps secrets and stays inside its tools.'),
  '/quality/judges': P('Named, versioned judges: the criteria, evidence and model that score an answer.', 'To see which version of which judge scored a run, or to write, test and publish a new one.'),
  '/quality/rules': P('Rules that say which live runs a judge scores, how many, and the most it may spend a day.', 'To start judging live traffic with a preview of the cost first, or to resume a rule that paused at its cap.'),
  '/quality/collections': P('Named sets of judges and free metrics, each with a pass bar.', 'To check one set of things on items or live runs and get a single pass or fail.'),
  '/quality/judge-log': P('Every judge attempt with its state, cost and spend against the caps.', 'To see what judging cost, why a run was skipped, or to retry a failed attempt.'),
  '/account/departments': P('The departments of this organization and the workspaces each owns.', 'To create a department, assign a workspace to one, start guided application setup, or appoint delegated administrators (department admins decided per department).'),
  '/account/monitor': P('The organization at a glance: spend against budget by department, runs and failures, applications by integration state, policy, evaluation, privacy and identity signals, and the alerts they raise. Every status is computed on the server and limited to what you may see.', 'Start here to find the department, workspace or application that needs attention, then drill down.'),
  '/monitor': P('This workspace at a glance: application and agent health, runs, cost, evaluation, would-deny calls, tokens and members, with the alerts they raise.', 'To check that every application is connected and healthy, or after an alert.'),
  '/account/workspaces': P('The workspaces of this organization: who is in each and what it may use.', 'To create a workspace or check who belongs where.'),
  '/account/organization': P('The shape of the organization as a tree: departments, workspaces and their agents, who is in each, and where every setting comes from. The Admin console opens here.', 'To see what the organization looks like, or to change a setting at the level it should apply.'),
  '/account/home': P('The Admin console by task: Get started, how the setup fits together and every page you can open, with what each is for.', 'To find a page, or to see what is left to set up.'),
  '/account/get-started': P('A checklist for setting this install up: sign-in, first agent, model, alerts, people and the first run.', 'To see what is left to set up, mark a step done or skip it.'),
  '/account/users': P('The people of this organization and their roles.', 'To add someone or change what they may do.'),
  '/account/groups': P('Groups of people that share the same grants.', 'To give a team access in one step.'),
  '/account/catalogs': P('The catalogs of this organization and their namespaces and grants.', 'To see where assets live and who may read them.'),
  '/account/tokens': P('API tokens for agents and integrations, and when each expires.', 'To create, rotate or revoke a token.'),
  '/account/identity': P('How people sign in (single sign-on and identity settings).', 'When setting up or changing sign-in.'),
  '/account/integrations': P('Connectors that send alerts and telemetry to the tools you already use, and whether each is working.', 'To connect Slack, Teams, a webhook or an OpenTelemetry backend, test it, or see why it is failing.'),
  '/account/connectors': P('The outside systems connected to this organization and whether each is working.', 'When a connector fails or a new system is added.'),
  '/account/gateways': P('The MCP and A2A gateways: which servers and agents are reachable, pinned or quarantined.', 'To review a quarantined server or a refused call.'),
  '/account/data-plane': P('Where run data is processed and stored for this organization.', 'To check where data lives before an audit.'),
  '/account/models': P('The models used for the agent, judging, compression and classification: which one is in force today, what it may be sent, what it costs, and how to add or test a connection.', 'To set up a local or hosted model, check it works, see why a role may not receive content, or decide whether a small model is worth keeping.'),
  '/account/reconciliation': P('Whether the usage we recorded matches what the provider billed, per day and model.', 'To check an invoice against recorded usage before paying or reporting it.'),
  '/account/setup': P('The deployment mode, the preset and the adopters of this install, with what is found and wired on the host. The command line and this page change the same settings.', 'To change how applications are governed (proxy, embedded or hybrid), apply a preset, or see the exact `aq adopt` command for each framework and client.'),
  '/account/features': P('Every feature switch: what can be turned on or off, what it does and costs, and who changed it last.', 'To enable or disable the CapMesh registry, the incident detector, evaluation judging or workspace token enforcement.'),
  '/account/extensions': P('The extensions installed here: what each asks for, who published it, whether it is verified, and where it is enabled.', 'To install a pack or connector, review its permissions, enable it for a scope, or stop it at once.'),
  '/account/agentic-posture': P('Concrete, measurable checks of how this install limits the agent risks in the OWASP Top 10 for Agentic Applications 2026, read from evidence it already holds; a few need a person to attest. It is a risk list, not a standard, so this is a posture check and not a compliance claim.', 'To see which risks are covered, partly covered or a gap, fix a failing criterion through its link, or attest a criterion that needs a person.'),
  '/account/compliance-frameworks': P('Readiness for GDPR, SOC 2, HIPAA, ISO 27001 and the EU AI Act, control by control, from evidence this install already holds; controls that need a person are attested here.', 'To enable a framework for a scope, run a scan, fix what failed, record an attestation, or export a report. It is readiness against the controls we can check, not a certification.'),
  '/account/capabilities': P('The capabilities the CapMesh registry brought in, their CapMesh status and evaluation, and which applications use them.', 'To connect a CapMesh registry or check a suspension reached the use lists.'),
  '/account/tools': P('The tool directory: tools agents may call, and which calls were refused.', 'To allow, withhold or describe a tool.'),
  '/account/agents': P('The agent directory: agents and what each may do.', 'To register an agent or change its reach.'),
  '/account/cost': P('Spend across the workspaces of this organization.', 'To see which workspace spends most.'),
  '/control-tower': P('This install at a glance: spend, runs and failures, applications by integration state, policy, evaluation and privacy signals, and the alerts they raise.', 'To check the whole install in one place before opening a single page.'),
  '/account/roles': P('What each built-in role may do, read from the permissions the server enforces, and the custom roles built on top.', 'To check what a role allows, or to build and assign a custom role.'),
  '/account/access-reviews': P('Periodic snapshots of who holds which role on the organization, a department or a workspace, and the decision made on each.', 'To confirm access is still needed, or to remove what is not.'),
  '/account/settings': P('Settings that apply to the whole organization, and who audits it.', 'To change an organization-wide default or appoint an auditor.'),
  '/account/audit': P('A record of organization-level changes: who changed what, and when.', 'To review an organization change.'),
  '/prompts': P('The versioned system and template prompts of a namespace: every immutable version, and the labels (production, staging) that point at one.', 'To read a version, compare two, add a version, move a label or roll a label back.'),
  '/tools': P('The tools agents in this workspace called, and how those calls went.', 'To see which tool fails or is refused.'),
  '/agents': P('The agents of this workspace, which are active and which went quiet.', 'To find a stale agent or open its runs.'),
  '/classic/agent-run': P('The earlier Agent run page, kept for detail: the spans, calls and context of one run.', 'When the run page does not show a detail you used to read here.'),
  '/classic/handoffs': P('The earlier Handoffs page, kept for detail: what agents passed to each other in a session.', 'When the Agents tab of the run does not show a handoff you need.'),
  '/classic/trace': P('The earlier Execution trace page, kept for detail: every span of a run in a tree.', 'When the Trace tab of the run does not show a span you need.'),
  '/classic/context-analytics': P('The earlier Context analytics page, kept for detail: what filled the context window.', 'When the Context tab of the run does not show the split you need.'),
  '/incidents/open': P('Incidents to review: flagged runs, who owns each and its status.', 'To pick up a flagged run or check who is on it.'),
  '/settings/general': P('The name and basic settings of this workspace.', 'To rename the workspace or check its defaults.'),
  '/settings/members': P('The people in this workspace and their roles.', 'To add someone to the workspace or change a role.'),
  '/settings/catalogs': P('The catalogs this workspace may use.', 'To check which catalogs feed this workspace.'),
  '/settings/tokens': P('The API tokens of this workspace and when each expires.', 'To create, rotate or revoke a workspace token.'),
}

// the instance Settings pages, as rows of the Admin console, share the note of their /settings page
for (const k of ['configuration', 'evaluation', 'incident-detector', 'telemetry', 'telemetry/schema', 'telemetry/me', 'privacy', 'privacy/custody']) PAGE_WHY['/account/' + k] = PAGE_WHY['/settings/' + k]

const WS_PREFIX = /^\/w\/[^/]+/

/** The note for a path (a /w/<workspace> prefix, a query and a trailing slash are ignored); null when the page has none. */
export function pageWhy(pathname) {
  if (!pathname) return null
  let p = String(pathname || '').split('?')[0].replace(WS_PREFIX, '')
  p = p === '' ? '/' : p.replace(/\/+$/, '') || '/'
  if (PAGE_WHY[p]) return PAGE_WHY[p]
  // a run page: /runs/<uuid> (its own tabs are query params; their sentences live in ds/runStory.js)
  if (RUN_PAGE.test(p)) return PAGE_WHY['/runs/:runId']
  // an incident detail: /incidents/<id> (the hub's own tabs, feed and agent, are matched above)
  if (INCIDENT_PAGE.test(p)) return PAGE_WHY['/incidents/:incidentId']
  // a sub-page (an item or a tab) of an account or workspace list takes that list's Why: /account/users/u1 -> /account/users,
  // /context-catalog/n1/assets -> /context-catalog; never above the list itself
  for (const [root, depth] of SUB_ROOTS) {
    if (!p.startsWith(root + '/')) continue
    const seg = p.split('/').filter(Boolean)
    for (let n = seg.length - 1; n >= depth; n--) { const k = '/' + seg.slice(0, n).join('/'); if (PAGE_WHY[k]) return PAGE_WHY[k] }
  }
  return null
}
const RUN_PAGE = /^\/runs\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const INCIDENT_PAGE = /^\/incidents\/[A-Za-z0-9._:-]{1,64}$/
const SUB_ROOTS = [['/governance', 2], ['/account', 2], ['/context-catalog', 1], ['/settings', 2]]
