//! The settings story: the chapters an admin reads, with a plain title and a one-line reason for each item.
//!
//! Every registry setting has exactly one entry here, keyed by its name. Other entries point at organisation
//! fields, panels and pages that are not registry settings.

/// One chapter of the story.
#[derive(Debug, Clone, Copy)]
pub struct Chapter {
    /// Stable identifier.
    pub id: &'static str,
    /// Heading.
    pub title: &'static str,
    /// One or two sentences that open the chapter.
    pub intro: &'static str,
    /// The items, in reading order.
    pub items: &'static [Item],
    /// True when the chapter starts folded.
    pub collapsed: bool,
}

/// One thing an admin can read or change.
#[derive(Debug, Clone, Copy)]
pub struct Item {
    /// `setting:CC_X`, `org:<field>`, `panel:org-name`, `panel:auditors` or `link:<path>`.
    pub r#ref: &'static str,
    /// Plain-language title.
    pub plain: &'static str,
    /// One line on why it matters.
    pub why: &'static str,
    /// True for the few items shown first.
    pub essential: bool,
}

const fn it(r#ref: &'static str, plain: &'static str, why: &'static str, essential: bool) -> Item {
    Item { r#ref, plain, why, essential }
}

static BASICS: [Item; 7] = [
    it("org:proxy_public_url", "Address people use to reach this install", "Setup instructions and connection snippets are built from this address.", true),
    it("panel:org-name", "Organization name", "Shown across the dashboard and on reports.", true),
    it("setting:CC_LOCAL_WORKSPACES", "Separate workspaces on this machine", "Off keeps everything in one shared workspace; changing it needs a restart.", false),
    it("setting:CC_DEPLOYMENT_MODE", "How applications are governed", "Through the proxy, inside the application, or both; the quickstart sets it and a restart applies a change.", false),
    it("setting:CC_MODERN_UI", "New interface for everyone by default", "Each person can still switch back to the Classic interface.", false),
    it("setting:CC_WIDGET_DASHBOARDS", "Widget dashboards as the opening view", "Off opens the Classic dashboards instead.", false),
    it("link:/account/models", "Connect a model", "Models need a provider key before requests can go through.", true),
];

static CONNECT: [Item; 9] = [
    it("org:unattributed_requests", "Requests that arrive without a workspace", "Decides whether they are counted anyway or turned away.", true),
    it("setting:CC_LOCAL_TOKEN_ENFORCEMENT", "Require a workspace token on every request", "Without a token, a request cannot be tied to a workspace.", true),
    it("setting:CC_TOKEN_EXPIRY_HOURS", "How long a token lasts, in hours", "Shorter lifetimes limit the damage if a token leaks; needs a restart.", false),
    it("org:token_default_days", "Default lifetime for new keys, in days", "Used when someone creates a key and does not pick a length.", false),
    it("org:token_max_days", "Longest lifetime a key may have, in days", "Nobody can create a key that outlasts this.", false),
    it("org:allow_client_provider_keys", "Let apps bring their own provider keys", "Those requests are billed to the app's key, not the one you connected.", false),
    it("setting:CC_DASHBOARD_CORS_ORIGINS", "Websites allowed to call the dashboard", "Only list sites you trust; needs a restart.", false),
    it("setting:CC_ROLE_VIEWS", "Pages and menus that depend on a person's role", "Changes what each role sees; it does not change who may do what.", false),
    it("panel:auditors", "Auditors", "People who can review activity without changing anything.", false),
];

static SAFETY: [Item; 6] = [
    it("setting:CC_ANOMALY", "Watch for unusual activity", "Raises an incident when traffic or cost looks abnormal.", true),
    it("setting:CC_ANOMALY_WEBHOOK_URL", "Where to send incident alerts", "Without it, nobody is told about an incident unless they open the dashboard.", true),
    it("setting:CC_ANOMALY_WEBHOOK_KIND", "Alert format", "Choose Slack or a generic webhook to match where alerts go.", false),
    it("setting:CC_ANOMALY_INTERVAL_S", "Seconds between unusual-activity checks", "Shorter means faster alerts and more background work.", false),
    it("setting:CC_INCIDENT_ESCALATE_H", "Hours before an unacknowledged incident escalates", "Zero never escalates.", false),
    it("setting:CC_PROXY_DEBUG", "Debug mode", "Holds live requests so they can be inspected; managed elsewhere.", false),
];

static COST: [Item; 7] = [
    it("setting:CC_SHADOW_RUNS", "Measure real savings with test re-sends", "Re-sends a sample of requests uncompressed to a provider, which costs money.", true),
    it("setting:CC_SHADOW_CONSENT", "Owner agrees to sampled requests going to the provider", "Required before any request is re-sent; the content goes to your provider.", false),
    it("setting:CC_SHADOW_SAMPLE_PCT", "Share of requests re-sent, in percent", "A higher share measures better and costs more.", false),
    it("setting:CC_SHADOW_CAP_CENTS", "Daily spend limit per workspace for re-sends, in cents", "Stops the re-sends once a workspace reaches it.", false),
    it("setting:CC_SHADOW_KILL", "Stop all re-sends now", "An emergency switch that overrides everything else.", false),
    it("setting:CC_RECONCILE_OK_PCT", "Invoice difference counted as matching, in percent", "Gaps up to this size are reported as fine.", false),
    it("setting:CC_RECONCILE_REVIEW_PCT", "Invoice difference that needs a look, in percent", "Gaps above this are reported as a mismatch.", false),
];

static QUALITY: [Item; 7] = [
    it("setting:CC_JUDGES_RULES", "Judge answers with models and rules", "Runs judge models on live traffic, which spends money.", true),
    it("setting:CC_EVAL_JUDGING_CEILING", "Most a workspace may share with judges", "Choose none, only details about a request, or the full content.", true),
    it("setting:CC_JUDGES_KILL", "Stop all judging now", "An emergency switch that overrides everything else.", false),
    it("setting:CC_JUDGES_WORKSPACE_CAP_CENTS", "Daily judging spend limit per workspace, in cents", "Judging stops for a workspace once it reaches this.", false),
    it("setting:CC_CLARITY_JUDGE_URL", "Address of the prompt clarity checker", "Where prompts are sent to be scored for clarity; needs a restart.", false),
    it("setting:CC_CLARITY_JUDGE_MODEL", "Model used to check prompt clarity", "Must be available at the checker's address; needs a restart.", false),
    it("setting:CC_CLARITY_JUDGE_TIMEOUT_S", "Seconds allowed per clarity check", "Slow machines may need more time; needs a restart.", false),
];

static PRIVACY: [Item; 3] = [
    it("setting:CC_COMPLIANCE_FRAMEWORKS", "Compliance checklists", "Adds GDPR, SOC 2, HIPAA and similar checks; it shows readiness, not certification.", true),
    it("link:/settings/privacy", "Content privacy", "Decides whether prompt and answer text is kept at all.", true),
    it("link:/settings/privacy/custody", "Re-identification", "Controls who may turn masked values back into the real ones.", false),
];

static EXTRAS: [Item; 7] = [
    it("setting:CC_CONNECTORS", "Connect the tools you already use", "Nothing connects until you set up a connector.", false),
    it("setting:CC_EXTENSIONS", "Extensions", "Lets admins install and manage add-on packs; none run until enabled.", false),
    it("setting:CC_EXTENSIONS_REMOTE", "Extensions that run on their own server", "Lets this install call a server the extension names, over signed requests.", false),
    it("setting:CC_EXT_TRUST_BUNDLED_SEED", "Trust the community starter items", "Allows the six unsigned items that ship with this package, unchanged.", false),
    it("setting:CC_ENFORCEMENT_COVERAGE", "Show which traffic the rules cover", "Read-only pages; off hides them.", false),
    it("setting:CC_RULE_STATS", "Show rule statistics graphs", "Counts only, no content; off hides the graphs.", false),
    it("setting:CC_PROMPT_SECRET_SCAN_OVERRIDE", "Let prompts with a key-like value be saved", "On stores the key in the prompt: every reader and every request using it gets it. Each such save is audited.", false),
];

static CHAPTERS: [Chapter; 7] = [
    Chapter { id: "basics", title: "Basics", intro: "Name this install, say where people reach it and connect a model.", items: &BASICS, collapsed: false },
    Chapter { id: "connect", title: "Connect and sign in", intro: "How requests and people are recognised, and for how long.", items: &CONNECT, collapsed: false },
    Chapter { id: "safety", title: "Safety and incidents", intro: "Get told when something unusual happens.", items: &SAFETY, collapsed: false },
    Chapter { id: "cost", title: "Cost", intro: "Measure real savings and check invoices. Some of this spends money.", items: &COST, collapsed: false },
    Chapter { id: "quality", title: "Quality", intro: "Judge answers and prompts. Judging uses models and can spend money.", items: &QUALITY, collapsed: false },
    Chapter { id: "privacy", title: "Privacy and compliance", intro: "What is kept, who can see it, and which standards you track.", items: &PRIVACY, collapsed: false },
    Chapter { id: "extras", title: "Extras", intro: "Optional features. Most installs can leave these as they are.", items: &EXTRAS, collapsed: true },
];

/// Plain-language labels for the options of a `choice` setting, as `(value, label)` pairs; empty for any other setting.
/// The raw value is what is stored and submitted; the label is only what an admin reads.
pub fn option_labels(name: &str) -> &'static [(&'static str, &'static str)] {
    match name {
        "CC_LOCAL_TOKEN_ENFORCEMENT" => &[
            ("attribute_only", "Accept it and file it under a workspace anyway"),
            ("require_token", "Refuse it"),
        ],
        "CC_EVAL_JUDGING_CEILING" => &[
            ("off", "Nothing"),
            ("metadata", "Only details about a request"),
            ("content", "The full content"),
        ],
        "CC_ANOMALY_WEBHOOK_KIND" => &[("webhook", "A generic webhook"), ("slack", "Slack")],
        "CC_DEPLOYMENT_MODE" => &[
            ("proxy", "Through the proxy (Claude Code, Codex, any client with a base URL)"),
            ("embedded", "Inside the application's own process (one import line)"),
            ("hybrid", "Both, attributed to one application"),
        ],
        "CC_CONNECTORS" => &[
            ("auto", "Automatic (on in a local install, off in a shared one)"),
            ("on", "On"),
            ("off", "Off"),
        ],
        _ => &[],
    }
}

/// The chapters in reading order.
pub fn chapters() -> &'static [Chapter] {
    &CHAPTERS
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;

    #[test]
    fn every_registry_setting_has_exactly_one_story_entry() {
        let refs: Vec<&str> = chapters().iter().flat_map(|c| c.items.iter()).filter_map(|i| i.r#ref.strip_prefix("setting:")).collect();
        let set: BTreeSet<&str> = refs.iter().copied().collect();
        assert_eq!(set.len(), refs.len(), "duplicate setting entry");
        let reg: BTreeSet<&str> = crate::instance_settings::registry().iter().map(|d| d.name).collect();
        assert_eq!(set, reg);
    }

    #[test]
    fn every_choice_setting_has_a_label_for_every_option() {
        use crate::instance_settings::Kind;
        for d in crate::instance_settings::registry() {
            let labels = option_labels(d.name);
            if let Kind::Choice(opts) = &d.kind {
                for o in opts.iter() {
                    assert!(labels.iter().any(|(v, l)| v == o && !l.trim().is_empty()), "{} has no label for {o}", d.name);
                }
                assert_eq!(labels.len(), opts.len(), "{} has a label for a value that is not an option", d.name);
            } else {
                assert!(labels.is_empty(), "{} is not a choice setting", d.name);
            }
        }
    }

    #[test]
    fn chapter_order_is_basics_connect_safety_cost_quality_privacy_extras() {
        let ids: Vec<&str> = chapters().iter().map(|c| c.id).collect();
        assert_eq!(ids, ["basics", "connect", "safety", "cost", "quality", "privacy", "extras"]);
    }

    #[test]
    fn at_most_three_essential_items_per_chapter() {
        for c in chapters() {
            assert!(c.items.iter().filter(|i| i.essential).count() <= 3, "{}", c.id);
        }
    }

    #[test]
    fn only_extras_is_collapsed() {
        for c in chapters() {
            assert_eq!(c.collapsed, c.id == "extras", "{}", c.id);
        }
    }

    #[test]
    fn every_item_has_plain_and_why_and_no_env_var_name_in_plain() {
        for i in chapters().iter().flat_map(|c| c.items.iter()) {
            assert!(!i.plain.trim().is_empty() && !i.why.trim().is_empty(), "{}", i.r#ref);
            assert!(!i.plain.starts_with("CC_") && !i.plain.contains("CC_"), "{}", i.r#ref);
        }
    }

    #[test]
    fn refs_use_known_forms() {
        let org = ["proxy_public_url", "unattributed_requests", "allow_client_provider_keys", "token_default_days", "token_max_days"];
        for i in chapters().iter().flat_map(|c| c.items.iter()) {
            let r = i.r#ref;
            let ok = r.starts_with("setting:") || r.starts_with("link:/") || r == "panel:org-name" || r == "panel:auditors"
                || r.strip_prefix("org:").is_some_and(|f| org.contains(&f));
            assert!(ok, "{r}");
        }
    }
}
