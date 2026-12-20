// What a person reads in the tooltip of a placeholder that STAYS visible (traffic, a setting or time can fill it). The register
// (registry.js and its sibling files) keeps the developer wording: table and column names, what would have to be built. The screens read
// these sentences instead, through noDataText / captureEntry, so no table or column name reaches a normal user. Each reason starts with
// "No" or "Not" (the register test relies on it). An id with no entry here keeps the register's own text.
export const USER_WORDS = {
  'overview.path-split': { why: 'Not split yet: runs do not say how they arrived (proxy, embedded SDK, gateway).', enable: 'Restart the dashboard once. Runs sent after that carry how they arrived; older runs read "Not recorded".' },
  'overview.origin-coverage': { why: 'Not shown: the share of runs whose origin was decided could not be read.', enable: 'Reload the page. If it keeps failing, update the dashboard server.' },
  'overview.overhead-trend': { why: 'No data yet: the time AgentQila adds to a request is not recorded by this proxy.', enable: 'Restart the proxy once on the current version. The tile fills as requests arrive.' },
  'overview.anomalies-trend': { why: 'No data yet: anomalies are only recorded while the incident detector is on.', enable: 'An admin can turn the incident detector on under Admin console, Incident detector.' },
  'overview.held-trend': { why: 'No data yet: held requests are only recorded while debug mode is on.', enable: 'Turn debug mode on under Debug, Setup. Each held request is then counted.' },
  'overview.budget-share': { why: 'No budget is set to compare spend with.', enable: 'Set a budget under Cost and savings, Limits.' },
  'mini.forecast': { why: 'No budget is set to compare the forecast with.', enable: 'Set a budget under Cost and savings, Limits.' },
  'run.latency-provider': { why: 'No response time was recorded for this run.', enable: 'Newer runs record it. Send a new request to see it.' },
  'trend.baseline': { why: 'Not enough history yet: less than 28 days.', enable: 'It fills in as your agents keep running.' },
  'topo.run_field': { why: 'Not recorded: this run has no value for this field.', enable: 'It appears when the agent sends the value.' },
  'replay-recorded': { why: 'No recorded requests: they could not be loaded, or this scope has none.', enable: 'Pick a scope that has runs.' },
  'replay-latency-a': { why: 'No response time: these requests were recorded without one.', enable: 'Newer runs record it; older runs cannot be filled.' },
  'prov-agent': { why: 'No agent or client name: this run did not say who sent it.', enable: 'Agents that send a name or client header are listed here.' },
  'prov-models': { why: 'No model call with usage is recorded for this run yet.', enable: 'It appears when the first model response arrives.' },
  'prov-origin': { why: 'Not decided: this run does not show whether a person, an agent or a hook started it.', enable: 'It appears for runs whose request carries enough to decide.' },
  'prov-rules-fired': { why: 'Not shown: the safety warnings of this run could not be read.', enable: 'Reload the page. If it keeps failing, check Debug, Setup.' },
  'prov-limits': { why: 'Not shown: the limits that applied to this run could not be read.', enable: 'Reload the page. If it keeps failing, check Debug, Setup.' },
  'prov-asset-created-by': { why: 'No creator is recorded for this asset.', enable: 'Shown for assets registered with an author.' },
  'eta-history': { why: 'Not enough finished runs of this kind to estimate how long this one will take.', enable: 'The estimate appears after more runs finish.' },
  'eta-unavailable': { why: 'No estimate: it is switched off or the dashboard cannot reach its database.', enable: 'Check that the dashboard is up to date and connected to its database.' },
  'compare.quality': { why: 'No quality score: this run has not been evaluated.', enable: 'Scores appear once the run has been scored under Quality.' },
  'compare.content': { why: 'No conversation text shown: storing text is off, your role may not read it, or the run kept none.', enable: 'An admin can turn on content storage under Instance settings, Privacy.' },
  'inc.detector': { why: 'No incident is recorded because the incident detector is off.', enable: 'An admin can turn it on under Admin console, Incident detector.' },
  'inc.expect-preview': { why: 'No preview: the history of this measure could not be read or is empty.', enable: 'Send traffic for a few days, then try again.' },
  'inc.owners-empty': { why: 'No one to assign to: this install has no active users or groups.', enable: 'Add a user or a group in the Admin console.' },
  'connect-recent-unreachable': { why: 'Not shown: this dashboard cannot read the proxy\'s list of recent requests.', enable: 'Check that the proxy is running (aq status) and that this dashboard can reach it.' },
}
