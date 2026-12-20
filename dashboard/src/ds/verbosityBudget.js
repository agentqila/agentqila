// Per-file budget of visible explanatory words (scripts/verbosity.mjs count with the shared tooltip rules) after the 2026-11-12
// verbosity pass. `moved`: text that moved into an InfoTip on this branch; `visible`: text that must stay visible (errors, warnings,
// empty states, trust labels). Generated once from the branch diff, then kept by hand; read by verbosity.test.js.
export const BUDGET = {
 "src/components/EvalCalibration.jsx": {
  "max": 47,
  "moved": [
   "The judge's score is hidden while you label,"
  ],
  "visible": []
 },
 "src/components/EvalFrontDoor.jsx": {
  "max": 34,
  "moved": [],
  "visible": []
 },
 "src/components/EvalProduction.jsx": {
  "max": 10,
  "moved": [
   "Cheap word-overlap estimates (CBE), per agent: not a"
  ],
  "visible": [
   "CBE estimates, per agent"
  ]
 },
 "src/components/HandoffReport.jsx": {
  "max": 8,
  "moved": [
   "Durations are first-to-last timestamp spans and include idle"
  ],
  "visible": []
 },
 "src/components/LlmSpendPanel.jsx": {
  "max": 17,
  "moved": [
   "The cached prompt was not reused, so those",
   "Vague requests are the likeliest to waste tokens."
  ],
  "visible": []
 },
 "src/components/ProxyOpsPanel.jsx": {
  "max": 8,
  "moved": [
   "They are not added into one success rate."
  ],
  "visible": []
 },
 "src/components/QualityHarness.jsx": {
  "max": 47,
  "moved": [
   "Two answers to the same task, in an"
  ],
  "visible": []
 },
 "src/components/TopFixesPanel.jsx": {
  "max": 30,
  "moved": [
   "this week = sessions started in the last"
  ],
  "visible": []
 },
 "src/components/WorkbenchInvestigation.jsx": {
  "max": 102,
  "moved": [
   "Imported local report, supplied by the operator. Source",
   "Accepted compiler passes; counts are estimates. Other transformation",
   "Diagnostic reproduction, not exact replay. Token figures are",
   "Inspect what changed, then test one hypothesis with"
  ],
  "visible": [
   "One independent case. Insufficient evidence for production promotion.",
   "Enter two valid request UUIDs, then compare again.",
   "not authenticated",
   "tokens estimated"
  ]
 },
 "src/components/WorkflowHistory.jsx": {
  "max": 139,
  "moved": [
   "Prompts, responses, conversation, tool events and configuration can",
   "Names the changed part (system prompt, tools, model",
   "Saving creates a new immutable revision. Approval applies",
   "Run it with a private local adapter key"
  ],
  "visible": [
   "Encrypted storage is unavailable. Ask an administrator to configure the workflow keys."
  ]
 },
 "src/components/ds/ClientsEditor.jsx": {
  "max": 34,
  "moved": [],
  "visible": []
 },
 "src/components/ds/CreateDialog.jsx": {
  "max": 0,
  "moved": [],
  "visible": []
 },
 "src/components/ds/IncidentExpect.jsx": {
  "max": 123,
  "moved": [
   "Recorded in the audit log and the incident"
  ],
  "visible": []
 },
 "src/components/ds/IncidentsBoard.jsx": {
  "max": 133,
  "moved": [
   "Each one is a single measure that left"
  ],
  "visible": [
   "No detections stored.",
   "This incident was changed by someone else just now. Close this and reload."
  ]
 },
 "src/components/ds/InfoTip.jsx": {
  "max": 0,
  "moved": [],
  "visible": []
 },
 "src/components/ds/OutputSplit.jsx": {
  "max": 0,
  "moved": [
   "Shares are of output tokens; dollar figures are"
  ],
  "visible": [
   "Dollar figures are estimates."
  ]
 },
 "src/components/ds/ProtectionSettings.jsx": {
  "max": 41,
  "moved": [
   "Masking controls display; encryption controls stored content. Neither"
  ],
  "visible": [
   "Unsaved changes. Runtime protection has not changed.",
   "This reduces protection relative to the current workspace configuration."
  ]
 },
 "src/components/ds/RoutingTools.jsx": {
  "max": 0,
  "moved": [
   "Asks the same matcher the proxy uses, over",
   "Each save keeps the file it replaces (the",
   "This page edits managed files in the dashboard's"
  ],
  "visible": []
 },
 "src/components/ds/RunControls.jsx": {
  "max": 19,
  "moved": [
   "The run keeps showing its real state; the"
  ],
  "visible": []
 },
 "src/components/ds/ScopeSearch.jsx": {
  "max": 17,
  "moved": [
   "The label an agent sends with each request;"
  ],
  "visible": []
 },
 "src/components/ds/Trend.jsx": {
  "max": 0,
  "moved": [
   "The latest value is still shown; a trend"
  ],
  "visible": []
 },
 "src/components/ds/UpstreamsEditor.jsx": {
  "max": 119,
  "moved": [],
  "visible": []
 },
 "src/components/ds/Wf.jsx": {
  "max": 0,
  "moved": [],
  "visible": []
 },
 "src/components/ds/WhyDo.jsx": {
  "max": 0,
  "moved": [],
  "visible": []
 },
 "src/components/guard/AnalyticsTab.jsx": {
  "max": 79,
  "moved": [],
  "visible": []
 },
 "src/components/guard/CacheMissesTab.jsx": {
  "max": 33,
  "moved": [],
  "visible": []
 },
 "src/components/guard/GuardCharts.jsx": {
  "max": 122,
  "moved": [],
  "visible": []
 },
 "src/components/guard/QualityMonitorTab.jsx": {
  "max": 50,
  "moved": [
   "Lossy features are compared with a small control"
  ],
  "visible": []
 },
 "src/components/models/ModelDetail.jsx": {
  "max": 94,
  "moved": [
   "Input tokens include cache reads and writes."
  ],
  "visible": []
 },
 "src/components/models/ModelsView.jsx": {
  "max": 40,
  "moved": [
   "Rows are per recorded model id: dated and"
  ],
  "visible": []
 },
 "src/components/run/DebugPanel.jsx": {
  "max": 20,
  "moved": [],
  "visible": []
 },
 "src/components/run/FlightRecorder.jsx": {
  "max": 35,
  "moved": [
   "Message structure, transformations, guard decisions, tool observations and",
   "Proposal → guard policy → reported result. Missing"
  ],
  "visible": [
   "Could not read flight-recorder metadata. Check access and refresh.",
   "Timeline reached its record limit; coverage is incomplete."
  ]
 },
 "src/components/run/RunHealthTab.jsx": {
  "max": 0,
  "moved": [
   "Tools and tool errors count the agent's own"
  ],
  "visible": [
   "Very large run: turn and agent figures cover the earliest rows only"
  ]
 },
 "src/components/run/RunTraceTab.jsx": {
  "max": 19,
  "moved": [
   "Pipeline for one request (as today). Each box"
  ],
  "visible": [
   "Select a request to see what AgentQila did to it.",
   "Very large run: handoff notes may be incomplete.",
   "Compare with previous turn"
  ]
 },
 "src/components/run/WarningGroup.jsx": {
  "max": 0,
  "moved": [
   "The cache may still have been hit; the"
  ],
  "visible": [
   "Predicted before the response was sent."
  ]
 },
 "src/components/topology/TopologyPanels.jsx": {
  "max": 83,
  "moved": [
   "Select a node (click it, or Tab to"
  ],
  "visible": []
 },
 "src/pages/Alerts.jsx": {
  "max": 51,
  "moved": [
   "Channels are shared with Guard rule actions; add"
  ],
  "visible": []
 },
 "src/pages/Anomalies.jsx": {
  "max": 89,
  "moved": [
   "The install-wide detector (a measure far from its"
  ],
  "visible": []
 },
 "src/pages/Connect.jsx": {
  "max": 52,
  "moved": [
   "Every snippet uses the placeholder",
   "Local mode needs no CC_URL."
  ],
  "visible": [
   "No address is set, so the snippets show the example",
   "This dashboard cannot read the proxy",
   "It can cost a fraction of a cent."
  ]
 },
 "src/pages/DebugSetup.jsx": {
  "max": 88,
  "moved": [
   "Debug mode lets you pause a live model",
   "The proxy decides each action; this page only",
   "Run it from the repository folder, in the",
   "This stops it cleanly (a hard kill can",
   "The state above flips to On (press Check",
   "Open the Debug page and use Add under",
   "Send a request through the proxy (replace YOUR_MODEL",
   "The request shows on the Debug page under",
   "With the switch above, press Turn off (or wait",
   "The same guide, with the files each command"
  ],
  "visible": [
   "A real request: it costs a few tokens once continued.",
   "Proxy already running? Do step 2 first."
  ]
 },
 "src/pages/Evaluation.jsx": {
  "max": 157,
  "moved": [
   "Dataset runs record one mean per level; a"
  ],
  "visible": []
 },
 "src/pages/Guard.jsx": {
  "max": 83,
  "moved": [
   "Rules the proxy (and apps using the runtime"
  ],
  "visible": []
 },
 "src/pages/Lineage.jsx": {
  "max": 114,
  "moved": [
   "Lineage is the story of one piece of",
   "Which model is not part of the lineage"
  ],
  "visible": []
 },
 "src/pages/Overview.jsx": {
  "max": 73,
  "moved": [
   "Closed hours come from an hourly rollup; the",
   "Run cost is lifetime (every call of the"
  ],
  "visible": []
 },
 "src/pages/RunsHeatmap.jsx": {
  "max": 251,
  "moved": [
   "The Compare runs tab does show them per"
  ],
  "visible": []
 },
 "src/pages/Security.jsx": {
  "max": 0,
  "moved": [
   "The proxy does not write guardrail events with"
  ],
  "visible": [
   "No guardrail events recorded for these runs."
  ]
 },
 "src/pages/Settings.jsx": {
  "max": 27,
  "moved": [
   "The Sources chip in the header still shows"
  ],
  "visible": []
 },
 "src/pages/account/Agents.jsx": {
  "max": 139,
  "moved": [
   "Remote A2A agents the gateway fronts. AQ holds"
  ],
  "visible": []
 },
 "src/pages/account/Connectors.jsx": {
  "max": 0,
  "moved": [],
  "visible": []
 },
 "src/pages/account/Cost.jsx": {
  "max": 44,
  "moved": [
   "AQ&apos;s priced spend for each gateway&apos;s traffic against"
  ],
  "visible": []
 },
 "src/pages/account/Gateways.jsx": {
  "max": 110,
  "moved": [
   "Register a Portkey or LiteLLM gateway to put"
  ],
  "visible": [
   "This key is shown once."
  ]
 },
 "src/pages/account/Runtime.jsx": {
  "max": 0,
  "moved": [
   "A host is one running process of an"
  ],
  "visible": []
 },
 "src/pages/account/Tools.jsx": {
  "max": 63,
  "moved": [
   "Servers the gateway fronts. AQ holds the credential"
  ],
  "visible": []
 },
 "src/pages/account/WorkspaceDetail.jsx": {
  "max": 25,
  "moved": [
   "A tool output, file, document or table over"
  ],
  "visible": []
 },
 "src/pages/hubs/OfflineEvalHub.jsx": {
  "max": 19,
  "moved": [
   "The quality harness (Run a quality check, Review"
  ],
  "visible": []
 },
 "src/pages/hubs/QualityHub.jsx": {
  "max": 19,
  "moved": [],
  "visible": []
 },
 "src/pages/hubs/RunsHub.jsx": {
  "max": 8,
  "moved": [
   "Pages that look at a run from another"
  ],
  "visible": [
   "Every view listed here is excluded by policy."
  ]
 },
 "src/pages/run/ProvenancePage.jsx": {
  "max": 0,
  "moved": [
   "The guard rules that did fire in this"
  ],
  "visible": [
   "Rules in force: not recorded per run."
  ]
 },
 "src/pages/run/ReplayPage.jsx": {
  "max": 14,
  "moved": [
   "Content is read in the proxy from the"
  ],
  "visible": []
 },
 "src/pages/settings/ConfigByLevel.jsx": {
  "max": 23,
  "moved": [
   "Ceiling = the highest level that sets it;"
  ],
  "visible": []
 },
 "src/pages/workspace/Agents.jsx": {
  "max": 24,
  "moved": [
   "An A2A 1.0 client calls an agent&rsquo;s gateway",
   "The snippets read it from the environment and"
  ],
  "visible": []
 },
 "src/pages/workspace/Tools.jsx": {
  "max": 65,
  "moved": [
   "An agent connects to a server&rsquo;s gateway URL",
   "The snippets read it from the environment and"
  ],
  "visible": []
 }
}
