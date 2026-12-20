//! The precedence rule: org mandatory, then project, then client default.
//!
//! Each control (`pii`, `secrets`, `unverified`, `label.<name>`) gets at most one setting per tier, the strictest
//! that fired in that tier. The project setting replaces the client default when both exist; the org setting is a
//! floor that neither can go below. So a client default can never weaken a mandatory org restriction, and neither
//! can a project.
use cc_policy::{Client, Provider};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// What a control does, from weakest to strictest (the derived `Ord` is the strictness order).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Effect {
    /// Nothing changes.
    Allow,
    /// Matching content is removed or tokenized before release.
    Redact,
    /// Nothing is released.
    Block,
}

/// Who set a control.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Tier {
    /// Organisation policy: mandatory, a floor.
    Org,
    /// Project policy: replaces client defaults.
    Project,
    /// Client or provider default (from `cc-policy`, or a client-tier rule).
    Client,
}

impl Tier {
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            Tier::Org => "org",
            Tier::Project => "project",
            Tier::Client => "client",
        }
    }
}

/// How the install is deployed (spec ruling R1: loopback single user is `local`; shared/Docker is `shared`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Deployment {
    /// One person on their own machine, one implicit project.
    Local,
    /// A shared or Docker install.
    Shared,
}

impl Deployment {
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            Deployment::Local => "local",
            Deployment::Shared => "shared",
        }
    }
}

/// One tier's setting for a control and the rule that made it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Setting {
    /// The effect.
    pub effect: Effect,
    /// Rule id (`client_default.<control>` for a built-in client default).
    pub rule_id: String,
    /// Rule version.
    pub rule_version: u32,
    /// The tier.
    pub tier: Tier,
}

/// The three tiers' settings for one control.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Layers {
    /// Org (mandatory floor).
    pub org: Option<Setting>,
    /// Project.
    pub project: Option<Setting>,
    /// Client default.
    pub client: Option<Setting>,
}

impl Layers {
    /// Record a setting in its tier, keeping the strictest one per tier (the first on a tie).
    pub fn set(&mut self, s: Setting) {
        let slot = match s.tier {
            Tier::Org => &mut self.org,
            Tier::Project => &mut self.project,
            Tier::Client => &mut self.client,
        };
        if slot.as_ref().is_none_or(|old| s.effect > old.effect) {
            *slot = Some(s);
        }
    }

    /// The deciding setting: the project's (else the client default), raised to the org floor. None: nothing set.
    pub fn resolve(&self) -> Option<&Setting> {
        let base = self.project.as_ref().or(self.client.as_ref());
        match (self.org.as_ref(), base) {
            (Some(o), Some(b)) => Some(if o.effect >= b.effect { o } else { b }),
            (Some(o), None) => Some(o),
            (None, b) => b,
        }
    }

    /// The resolved effect (`Allow` when nothing is set).
    pub fn effect(&self) -> Effect {
        self.resolve().map_or(Effect::Allow, |s| s.effect)
    }
}

/// Built-in client defaults for the controls `pii`, `secrets` and `unverified`, from `cc-policy`'s provider and
/// client switches (`pii_redaction`, `secrets_block`) and the deployment (ruling R2: unverified packages block in a
/// shared install, are allowed with a warning on a local one). Unknown names fall back to `generic` / `unknown`.
pub fn client_defaults(provider: &str, client: &str, deployment: Deployment) -> BTreeMap<String, Effect> {
    let p = match provider {
        "anthropic" => Provider::Anthropic,
        "openai" => Provider::OpenAi,
        _ => Provider::Generic,
    };
    let c = match client {
        "claude_code" => Client::ClaudeCode,
        "codex" => Client::Codex,
        "cursor" => Client::Cursor,
        "sdk" => Client::Sdk,
        _ => Client::Unknown,
    };
    let (policy, _) = cc_policy::resolve(p, c, &serde_json::Value::Null);
    let on = |rule: &str, yes: Effect| if policy.on(rule) { yes } else { Effect::Allow };
    BTreeMap::from([
        ("pii".to_string(), on("pii_redaction", Effect::Redact)),
        ("secrets".to_string(), on("secrets_block", Effect::Redact)),
        (
            "unverified".to_string(),
            match deployment {
                Deployment::Shared => Effect::Block,
                Deployment::Local => Effect::Allow,
            },
        ),
    ])
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(effect: Effect, tier: Tier, id: &str) -> Setting {
        Setting { effect, rule_id: id.into(), rule_version: 1, tier }
    }

    #[test]
    fn a_client_default_cannot_weaken_a_mandatory_org_restriction() {
        let mut l = Layers::default();
        l.set(s(Effect::Allow, Tier::Client, "client_default.pii"));
        l.set(s(Effect::Redact, Tier::Org, "org.pii"));
        assert_eq!(l.effect(), Effect::Redact);
        assert_eq!(l.resolve().unwrap().rule_id, "org.pii");
    }

    #[test]
    fn a_project_cannot_weaken_org_either() {
        let mut l = Layers::default();
        l.set(s(Effect::Block, Tier::Org, "org.finance"));
        l.set(s(Effect::Allow, Tier::Project, "project.finance_ok"));
        assert_eq!(l.effect(), Effect::Block);
    }

    #[test]
    fn project_replaces_the_client_default_in_both_directions() {
        let mut loosen = Layers::default();
        loosen.set(s(Effect::Redact, Tier::Client, "client_default.pii"));
        loosen.set(s(Effect::Allow, Tier::Project, "project.pii_ok"));
        assert_eq!(loosen.effect(), Effect::Allow);
        let mut tighten = Layers::default();
        tighten.set(s(Effect::Allow, Tier::Client, "client_default.pii"));
        tighten.set(s(Effect::Redact, Tier::Project, "project.pii"));
        assert_eq!(tighten.effect(), Effect::Redact);
    }

    #[test]
    fn org_stricter_than_needed_wins_and_stricter_base_wins_over_a_weak_floor() {
        let mut l = Layers::default();
        l.set(s(Effect::Redact, Tier::Org, "org.pii"));
        l.set(s(Effect::Block, Tier::Project, "project.pii_block"));
        assert_eq!(l.resolve().unwrap().rule_id, "project.pii_block");
    }

    #[test]
    fn within_a_tier_the_strictest_setting_is_kept() {
        let mut l = Layers::default();
        l.set(s(Effect::Redact, Tier::Project, "a"));
        l.set(s(Effect::Allow, Tier::Project, "b"));
        l.set(s(Effect::Block, Tier::Project, "c"));
        l.set(s(Effect::Block, Tier::Project, "d"));
        assert_eq!(l.resolve().unwrap().rule_id, "c");
        assert_eq!(Layers::default().effect(), Effect::Allow);
    }

    #[test]
    fn client_defaults_follow_cc_policy() {
        let cc = client_defaults("anthropic", "claude_code", Deployment::Local);
        assert_eq!(cc["pii"], Effect::Allow, "cc-policy turns pii_redaction off for Claude Code");
        assert_eq!(cc["secrets"], Effect::Allow, "and warns instead of blocking secrets");
        let sdk = client_defaults("generic", "sdk", Deployment::Local);
        assert_eq!((sdk["pii"], sdk["secrets"]), (Effect::Redact, Effect::Redact));
        assert_eq!(sdk["unverified"], Effect::Allow);
        assert_eq!(client_defaults("generic", "sdk", Deployment::Shared)["unverified"], Effect::Block);
        assert_eq!(client_defaults("??", "??", Deployment::Local)["pii"], Effect::Redact);
    }

    #[test]
    fn openai_codex_and_cursor_redact_and_an_unknown_client_follows_the_deployment() {
        for (provider, client) in [("openai", "sdk"), ("openai", "codex"), ("generic", "codex"), ("openai", "cursor"), ("anthropic", "cursor")] {
            let d = client_defaults(provider, client, Deployment::Local);
            assert_eq!((d["pii"], d["secrets"]), (Effect::Redact, Effect::Redact), "{provider}+{client}");
        }
        let cc_on_openai = client_defaults("openai", "claude_code", Deployment::Local);
        assert_eq!((cc_on_openai["pii"], cc_on_openai["secrets"]), (Effect::Redact, Effect::Allow), "secrets_block is off for Claude Code on any provider");
        for provider in ["anthropic", "openai", "generic", "??"] {
            assert_eq!(client_defaults(provider, "mystery", Deployment::Shared)["unverified"], Effect::Block, "{provider}: shared blocks");
            assert_eq!(client_defaults(provider, "mystery", Deployment::Local)["unverified"], Effect::Allow, "{provider}: local warns (allow + warning reason)");
        }
    }
}
