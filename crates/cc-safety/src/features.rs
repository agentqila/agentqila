//! The features switchboard catalog: every capability an administrator can turn on or off, in plain words.
//!
//! A feature either maps to an editable instance setting (`setting`, validated and resolved by `instance_settings`)
//! or is switched on another page (`link`); a linked switch is shown, never re-implemented here.

/// One switchable capability.
#[derive(Debug, Clone, Copy)]
pub struct FeatureDef {
    /// Stable id.
    pub id: &'static str,
    /// Group heading on the page.
    pub group: &'static str,
    /// Short name.
    pub title: &'static str,
    /// One sentence: what turning it on does.
    pub on: &'static str,
    /// One sentence: what turning it off does.
    pub off: &'static str,
    /// One sentence: what it costs or risks.
    pub cost: &'static str,
    /// The `instance_settings` name that edits it, when it is editable here.
    pub setting: Option<&'static str>,
    /// The page that owns the switch, when it is not editable here.
    pub link: Option<&'static str>,
    /// True when it only exists in a shared (hosted) install.
    pub shared_only: bool,
}

static CATALOG: [FeatureDef; 20] = [
    FeatureDef { id: "incident_detector", group: "Monitoring", title: "Incident detector",
        on: "Watches runs for cost, error and behaviour anomalies and opens incidents.",
        off: "No incidents are opened and no notifications are sent.",
        cost: "Runs a periodic check on stored run data; a notification URL sends incident titles to that service.",
        setting: Some("CC_ANOMALY"), link: None, shared_only: false },
    FeatureDef { id: "widget_dashboards", group: "Display", title: "Widget dashboards",
        on: "Overview, Control Tower and Cost open as widget dashboards by default.",
        off: "Those pages open in their Classic view by default, and both views stay one click apart.",
        cost: "Nothing beyond the dashboards' own queries, and the Classic pages are never removed.",
        setting: Some("CC_WIDGET_DASHBOARDS"), link: None, shared_only: false },
    FeatureDef { id: "judges_rules", group: "Evaluation", title: "Judges, rules and metric collections",
        on: "Rules choose finished runs and named judges score them, within a daily spend cap per rule and per workspace.",
        off: "No rule is scanned and no judge is run by a rule; the Judges pages are hidden and everything else is unchanged.",
        cost: "Each judged run is a model call billed to the judge provider, capped per rule and per workspace per day, and only when evaluation judging is set to content.",
        setting: Some("CC_JUDGES_RULES"), link: None, shared_only: false },
    FeatureDef { id: "enforcement_coverage", group: "Governance", title: "Enforcement coverage",
        on: "A Coverage page shows what share of recorded model calls went through governance, per application, with trend and optional targets.",
        off: "The Coverage page and its routes are hidden; nothing else changes.",
        cost: "Nothing is spent: it reads execution-node counts the install already stores and keeps a small daily summary.",
        setting: Some("CC_ENFORCEMENT_COVERAGE"), link: None, shared_only: false },
    FeatureDef { id: "rule_statistics", group: "Governance", title: "Rule statistics graphs",
        on: "The Guard rules table shows a firing graph per rule and an expanded chart with the busiest rules, block rate and a summary.",
        off: "The graphs and the activity route are hidden; the rule table still shows its numbers.",
        cost: "Nothing is spent: it counts firing rows the install already stores, over at most 30 days and 24 rules per call.",
        setting: Some("CC_RULE_STATS"), link: None, shared_only: false },
    FeatureDef { id: "shadow_runs", group: "Evaluation", title: "Shadow runs (measured savings)",
        on: "A small sample of requests is also sent to the provider uncompressed, so the real saving is measured instead of estimated.",
        off: "No request is re-sent; savings stay estimates and are labelled so.",
        cost: "Each sampled request is a second provider call billed to you, stopped by the owner's consent, the sample rate, a daily cap per workspace and a kill switch.",
        setting: Some("CC_SHADOW_RUNS"), link: None, shared_only: false },
    FeatureDef { id: "proxy_debug", group: "Monitoring", title: "Debug mode (holds live requests)",
        on: "The dashboard and proxy write extra diagnostic detail to their logs.",
        off: "Only normal operational logging is written.",
        cost: "Larger logs and more load, so leave it off outside a debugging session.",
        setting: Some("CC_PROXY_DEBUG"), link: None, shared_only: false },
    FeatureDef { id: "evaluation_judging", group: "Evaluation", title: "Evaluation judging ceiling",
        on: "Sets the most a workspace may let a judge model read: off, metadata only, or content.",
        off: "No workspace can use judged evaluation.",
        cost: "Content judging sends prompt text to the judge model and spends its tokens.",
        setting: Some("CC_EVAL_JUDGING_CEILING"), link: None, shared_only: false },
    FeatureDef { id: "async_eval_coverage", group: "Evaluation", title: "Asynchronous evaluation coverage",
        on: "A background pipeline evaluates the share of runs a workspace chooses.",
        off: "Runs are only evaluated when someone starts an evaluation.",
        cost: "Judge calls cost money and are capped per month, and the page shows the estimate.",
        setting: None, link: Some("/settings/evaluation"), shared_only: false },
    FeatureDef { id: "local_workspaces", group: "Access", title: "Workspaces in local mode",
        on: "A local install uses workspaces, members and tokens like a shared one.",
        off: "A local install has one implicit workspace and no Account console.",
        cost: "More structure to administer, and a change needs a restart.",
        setting: Some("CC_LOCAL_WORKSPACES"), link: None, shared_only: false },
    FeatureDef { id: "workspace_token_enforcement", group: "Access", title: "Workspace token enforcement",
        on: "A request without a valid workspace token is refused.",
        off: "A request without a token is accepted and attributed to the default workspace.",
        cost: "Clients that lack a token stop working until they are given one.",
        setting: Some("CC_LOCAL_TOKEN_ENFORCEMENT"), link: None, shared_only: false },
    FeatureDef { id: "modern_ui", group: "Interface", title: "Modern interface by default",
        on: "People who have not chosen an interface see the Modern UI first.",
        off: "People who have not chosen an interface see the Classic UI first.",
        cost: "Nothing is removed: the Classic UI stays one click away and a person's own choice always wins.",
        setting: Some("CC_MODERN_UI"), link: None, shared_only: false },
    FeatureDef { id: "role_views", group: "Access", title: "Role-based views",
        on: "A role carries its pages, navigation and landing, and an admin can preview it (shared mode).",
        off: "Everyone sees the navigation of their built-in role, and custom roles only grant actions.",
        cost: "Access control does not change: the flag only turns the role experience and its editor on or off.",
        setting: Some("CC_ROLE_VIEWS"), link: None, shared_only: true },
    FeatureDef { id: "capmesh_registry", group: "Registries", title: "CapMesh registry",
        on: "The organization follows a CapMesh registry and imports its capabilities as catalog assets.",
        off: "Nothing is synced, and capabilities already imported stay but go stale.",
        cost: "A background worker polls the registry URL, and a suspension there denies the capability here.",
        setting: None, link: Some("/account/capabilities"), shared_only: true },
    FeatureDef { id: "content_capture", group: "Data", title: "Content capture",
        on: "The proxy keeps redacted prompt and answer text so runs can be replayed and judged.",
        off: "The proxy keeps metrics only, with no text.",
        cost: "Stores text at rest under the chosen privacy mode, which is the main data-protection decision.",
        setting: None, link: Some("/settings/privacy"), shared_only: false },
    FeatureDef { id: "telemetry_export", group: "Data", title: "Telemetry export",
        on: "Run data leaves this install for your observability tool, minus the fields you exclude.",
        off: "Nothing is exported.",
        cost: "Data leaves your network, and the schema page controls which fields.",
        setting: None, link: Some("/settings/telemetry"), shared_only: false },
    FeatureDef { id: "extensions", group: "Registries", title: "Extensions",
        on: "Declarative packs (connector presets, dashboards, widgets) and reviewed extensions can be installed and enabled per scope.",
        off: "No extension can be installed or enabled; ones already installed stay stored and do nothing.",
        cost: "Installing runs no code, and each extension lists its permissions for review before it can be enabled.",
        setting: Some("CC_EXTENSIONS"), link: None, shared_only: false },
    FeatureDef { id: "extensions_remote", group: "Registries", title: "Out-of-process extensions",
        on: "An enabled extension may be called over HTTP at its own declared host, with signed requests and metadata only.",
        off: "No extension is ever called; connectors, judges and enrichments that need a server stay idle.",
        cost: "Metadata leaves this install for the hosts an administrator approved; a second approver is needed on a shared install.",
        setting: Some("CC_EXTENSIONS_REMOTE"), link: None, shared_only: false },
    FeatureDef { id: "compliance_frameworks", group: "Governance", title: "Compliance frameworks",
        on: "Administrators enable GDPR, SOC 2, HIPAA, ISO 27001 and EU AI Act packs per scope, run a scan and read readiness per control.",
        off: "The Compliance frameworks page and its routes are hidden; nothing else changes.",
        cost: "Nothing is spent: a scan reads evidence the install already holds, and the result is readiness against the controls we can check, not a certification or legal advice.",
        setting: Some("CC_COMPLIANCE_FRAMEWORKS"), link: None, shared_only: false },
    FeatureDef { id: "a2a_gateway", group: "Gateways", title: "Agent-to-agent gateway",
        on: "Agents can call each other through a governed gateway with registry, policy and audit.",
        off: "Agent-to-agent calls are not brokered.",
        cost: "Adds a hop to each agent call and a registry to keep current.",
        setting: None, link: Some("/account/gateways"), shared_only: true },
];

/// Every switchable feature, in page order.
pub fn catalog() -> &'static [FeatureDef] {
    &CATALOG
}

/// Plain words for what a set (or unset) environment variable means for an editable setting.
/// `locked` is the resolver's answer for the current environment.
pub fn env_note(name: &str, locked: bool) -> String {
    use crate::instance_settings::{find, EnvRole};
    match (find(name).map(|d| d.env), locked) {
        (None, _) => format!("{name} is not editable here."),
        (Some(EnvRole::Lock), true) => format!("Locked: the environment variable {name} is set on the server, so it decides. Change it there."),
        (Some(EnvRole::Ceiling), true) => format!("Locked: the environment variable {name} is the installation ceiling and says off. It cannot be turned on here."),
        (Some(EnvRole::Ceiling), false) => format!("The environment variable {name} is a ceiling: this page may narrow it but not raise it."),
        (Some(EnvRole::Default), _) => format!("The environment variable {name} only sets the default; a value saved here overrides it."),
        (Some(EnvRole::Lock), false) => format!("Editable here while {name} is unset; setting that environment variable later locks it."),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::instance_settings::find;

    #[test]
    fn ids_unique_and_text_is_one_sentence() {
        let mut ids: Vec<_> = catalog().iter().map(|f| f.id).collect();
        ids.sort();
        ids.dedup();
        assert_eq!(ids.len(), catalog().len());
        for f in catalog() {
            for s in [f.on, f.off, f.cost] {
                assert!(s.ends_with('.') && !s.contains(". "), "{}: {s}", f.id);
            }
        }
    }

    #[test]
    fn every_feature_has_exactly_one_control() {
        for f in catalog() {
            assert!(f.setting.is_some() != f.link.is_some(), "{}", f.id);
            if let Some(s) = f.setting {
                assert!(find(s).is_some(), "{} maps to unknown setting {s}", f.id);
            }
            if let Some(l) = f.link {
                assert!(l.starts_with('/'), "{}", f.id);
            }
        }
    }

    #[test]
    fn env_note_names_the_variable() {
        assert!(env_note("CC_LOCAL_WORKSPACES", true).contains("CC_LOCAL_WORKSPACES"));
        assert!(env_note("CC_ANOMALY", true).contains("cannot be turned on"));
        assert!(env_note("CC_ANOMALY", false).contains("narrow"));
        assert!(env_note("NOPE", false).contains("not editable"));
    }
}
