//! I7 (a derived or compressed copy inherits restrictions) and I8 (a blocked item cannot be released through
//! re-import, replay, relabelling or a derived copy) through the public API.
use cc_handoff_gov::policy::DEFAULT_POLICY_JSON;
use cc_handoff_gov::*;
use std::collections::{BTreeMap, BTreeSet};

const KEY: [u8; 32] = [5u8; 32];
const FORECAST: &str = "Q3 forecast: revenue 4.2M, margin 31 percent, two accounts at risk.";

fn gov() -> Governor {
    let cfg = GovernorConfig {
        project: "local".into(),
        deployment: Deployment::Local,
        client: "sdk".into(),
        provider: "generic".into(),
        roles: BTreeMap::from([("agent-fin".to_string(), BTreeSet::from(["finance".to_string()]))]),
    };
    Governor::new(cfg, &KEY, None, HandoffPolicy::default_policy(), [7u8; 16]).unwrap()
}

fn finance_item(id: &str, export: bool) -> Item {
    Item {
        id: id.into(),
        source_type: "doc".into(),
        source_name: "forecast".into(),
        form: Form::Original,
        content: FORECAST.into(),
        restrictions: Restrictions { labels: BTreeSet::from(["finance".to_string()]), original_content: true, export },
        parent_ids: vec![],
        transformations: vec![],
        received_via: vec![],
    }
}

fn send(g: &Governor, pid: &str, sender: &str, to: &str, items: Vec<Item>, now: u64) -> Result<String, SealError> {
    let d = PackageDraft { package_id: pid.into(), sender: sender.into(), recipients: vec![to.into()], ttl_s: 600, items };
    g.seal(d, now).map(|p| serde_json::to_string(&p).unwrap())
}

fn codes(d: &Decision) -> Vec<String> {
    d.record.reasons.iter().map(|r| r.code.clone()).collect()
}

#[test]
fn i7_a_compressed_copy_keeps_the_finance_restriction_across_a_second_hop() {
    let g = gov();
    let first = g.import(&send(&g, "p1", "agent-a", "agent-fin", vec![finance_item("f1", true)], 100).unwrap(), "agent-fin", 101);
    assert_eq!(first.verdict, Verdict::Allow);
    let copy = compress_item(&first.items[0], "O2").unwrap();
    assert!(copy.restrictions.labels.contains("finance"));
    let second = g.import(&send(&g, "p2", "agent-fin", "agent-b", vec![copy], 102).unwrap(), "agent-b", 103);
    assert_eq!(second.verdict, Verdict::Block);
    assert_eq!(codes(&second), vec!["control.label.finance"]);
    assert_eq!(second.record.items[0].parent_ids, vec!["f1".to_string()]);
}

#[test]
fn i7_a_no_export_item_and_its_copies_cannot_be_passed_on() {
    let g = gov();
    let got = g.import(&send(&g, "p1", "agent-a", "agent-fin", vec![finance_item("f1", false)], 100).unwrap(), "agent-fin", 101);
    assert_eq!(got.verdict, Verdict::Allow, "the owner may send it once");
    assert_eq!(send(&g, "p2", "agent-fin", "agent-fin2", vec![got.items[0].clone()], 102).unwrap_err().code(), "export_not_permitted");
    let copy = compress_item(&got.items[0], "O2").unwrap();
    assert_eq!(send(&g, "p3", "agent-fin", "agent-fin2", vec![copy], 102).unwrap_err().code(), "export_not_permitted");
}

#[test]
fn i8_a_blocked_item_stays_blocked_through_reimport_relabelling_and_copies() {
    let g = gov();
    let p1 = send(&g, "p1", "agent-a", "agent-b", vec![finance_item("f1", true)], 100).unwrap();
    assert_eq!(codes(&g.import(&p1, "agent-b", 101)), vec!["control.label.finance"]);
    assert_eq!(codes(&g.import(&p1, "agent-b", 102)), vec!["previously_blocked"], "re-import");

    let mut stripped = finance_item("f1-copy", true);
    stripped.restrictions.labels.clear();
    let p2 = send(&g, "p2", "agent-a", "agent-b", vec![stripped], 103).unwrap();
    assert_eq!(codes(&g.import(&p2, "agent-b", 104)), vec!["previously_blocked"], "same content, label removed");

    let mut copy = compress_item(&finance_item("f1", true), "O2").unwrap();
    copy.restrictions.labels.clear();
    let p3 = send(&g, "p3", "agent-a", "agent-b", vec![copy], 105).unwrap();
    assert_eq!(codes(&g.import(&p3, "agent-b", 106)), vec!["previously_blocked"], "a copy of a blocked item, label removed");

    let ok = send(&g, "p4", "agent-a", "agent-fin", vec![finance_item("f1", true)], 107).unwrap();
    assert_eq!(g.import(&ok, "agent-fin", 108).verdict, Verdict::Allow, "blocked for agent-b only");
}

#[test]
fn i8_an_allowed_package_cannot_be_replayed() {
    let g = gov();
    let p = send(&g, "p1", "agent-a", "agent-b", vec![Item { restrictions: Restrictions::default(), ..finance_item("i1", true) }], 100).unwrap();
    assert_eq!(g.import(&p, "agent-b", 101).verdict, Verdict::Allow);
    assert_eq!(codes(&g.import(&p, "agent-b", 102)), vec!["replayed"]);
}

#[test]
fn i8_the_blocked_set_survives_a_restart_through_the_host() {
    let g = gov();
    let p1 = send(&g, "p1", "agent-a", "agent-b", vec![finance_item("f1", true)], 100).unwrap();
    g.import(&p1, "agent-b", 101);
    let saved = serde_json::to_string(&g.blocked()).unwrap();
    let fresh = gov();
    fresh.restore_blocked(serde_json::from_str(&saved).unwrap()).unwrap();
    assert_eq!(codes(&fresh.import(&p1, "agent-b", 102)), vec!["previously_blocked"]);
    let mut stripped = finance_item("f1-copy", true);
    stripped.restrictions.labels.clear();
    let p2 = send(&g, "p2", "agent-a", "agent-b", vec![stripped], 103).unwrap();
    assert_eq!(codes(&fresh.import(&p2, "agent-b", 104)), vec!["previously_blocked"], "relabelled copy after restart");
    let mut copy = compress_item(&finance_item("f1", true), "O2").unwrap();
    copy.restrictions.labels.clear();
    let p3 = send(&g, "p3", "agent-a", "agent-b", vec![copy], 105).unwrap();
    assert_eq!(codes(&fresh.import(&p3, "agent-b", 106)), vec!["previously_blocked"], "compressed copy after restart");
    assert!(!saved.contains("Q3 forecast"), "the blocked set holds ids and keyed digests only");
}

#[test]
fn i8_the_blocked_set_is_rebuilt_from_stored_records() {
    let g = gov();
    let p1 = send(&g, "p1", "agent-a", "agent-b", vec![finance_item("f1", true)], 100).unwrap();
    let d = g.import(&p1, "agent-b", 101);
    let records = serde_json::to_string(&[&d.record]).unwrap();
    let fresh = gov();
    let summary = fresh.restore_from_records(&records, 102, 0).unwrap();
    assert_eq!((summary.records, summary.blocked_entries > 0), (1, true));
    assert_eq!(codes(&fresh.import(&p1, "agent-b", 103)), vec!["previously_blocked"]);
    assert!(fresh.restore_blocked(vec![BlockedEntry { recipient: "bad recipient".into(), kind: BlockedKind::Package, value: "p".into() }]).is_err());
}

#[test]
fn i8_an_unverified_or_misrouted_block_does_not_poison_the_blocked_set() {
    let g = gov();
    // A misrouted sealed package (agent-c is not a recipient) adds nothing.
    let p1 = send(&g, "p1", "agent-a", "agent-b", vec![finance_item("f1", true)], 100).unwrap();
    assert_eq!(codes(&g.import(&p1, "agent-c", 101)), vec!["recipient_not_listed"]);
    assert_eq!(codes(&g.import(&p1, "agent-b", 102)), vec!["control.label.finance"], "judged on its content, not previously_blocked");
    // agent-fin (a finance role) imports a package that was not addressed to it: refused, and nothing is blocked for it.
    let p5 = send(&g, "p5", "agent-a", "agent-b", vec![finance_item("f5", true)], 103).unwrap();
    assert_eq!(codes(&g.import(&p5, "agent-fin", 104)), vec!["recipient_not_listed"]);
    let p6 = send(&g, "p6", "agent-a", "agent-fin", vec![finance_item("f5", true)], 105).unwrap();
    assert_eq!(g.import(&p6, "agent-fin", 106).verdict, Verdict::Allow, "the misrouted import poisoned nothing");
    // A legacy package naming finance content is blocked by itself but never blocks a later sealed copy.
    let shared = Governor::new(
        GovernorConfig { project: "local".into(), deployment: Deployment::Shared, client: "sdk".into(), provider: "generic".into(), roles: BTreeMap::new() },
        &KEY,
        None,
        HandoffPolicy::default_policy(),
        [7u8; 16],
    )
    .unwrap();
    let old = serde_json::json!({"package_id": "old1", "source_agent_id": "default", "span_id": "", "created_at": 1.0,
        "entries": [{"packet_id": "k1", "source_type": "tool", "source_name": "x", "compressed_text": "hello world", "tokens": 1}],
        "total_tokens": 1, "compression_summary": {}})
    .to_string();
    let d = shared.import(&old, "agent-b", 10);
    assert_eq!(codes(&d), vec!["control.unverified"]);
    assert!(shared.blocked().is_empty(), "a legacy block adds nothing");
    let ok = send(&shared, "p9", "agent-a", "agent-b", vec![Item { restrictions: Restrictions::default(), content: "hello world".into(), ..finance_item("k1", true) }], 20).unwrap();
    assert_eq!(shared.import(&ok, "agent-b", 21).verdict, Verdict::Allow);
}

#[test]
fn a_stricter_org_block_on_secrets_beats_the_builtin_redact_floor() {
    let mut v: serde_json::Value = serde_json::from_str(DEFAULT_POLICY_JSON).unwrap();
    v["rules"].as_array_mut().unwrap().push(serde_json::json!({"id": "org.secrets_block", "version": 2, "tier": "org", "control": "secrets",
                                                                 "when": {"metric": "secrets.count", "op": ">", "value": 0}, "then": "block"}));
    let cfg = GovernorConfig { project: "local".into(), deployment: Deployment::Local, client: "sdk".into(), provider: "generic".into(), roles: BTreeMap::new() };
    let g = Governor::new(cfg, &KEY, None, HandoffPolicy::load(&v.to_string()).unwrap(), [7u8; 16]).unwrap();
    let secret = format!("key sk-ant-api03-{}", "A".repeat(40));
    let item = Item { restrictions: Restrictions::default(), content: secret, ..finance_item("s1", true) };
    let d = g.import(&send(&g, "p1", "agent-a", "agent-b", vec![item], 100).unwrap(), "agent-b", 101);
    assert_eq!(d.verdict, Verdict::Block);
    assert_eq!(codes(&d), vec!["control.secrets"]);
    assert_eq!(d.record.reasons[0].rule_id, "org.secrets_block");
    assert!(d.items.is_empty());
}
