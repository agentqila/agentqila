use super::run::*;
use super::*;

fn vals(pairs: &[(&str, &str)]) -> BTreeMap<String, String> {
    let mut m: BTreeMap<String, String> = registry().iter().map(|d| (d.name.to_string(), d.default.to_string())).collect();
    for (k, v) in pairs {
        m.insert((*k).to_string(), (*v).to_string());
    }
    m
}
fn ok() -> CheckContext {
    CheckContext { price_known: true, estimate_usd_per_day: Some(12.0) }
}
fn gate_ok() -> GateFacts {
    let mut ev = BTreeMap::new();
    for k in ["input", "response", "retrieval_context", "plan", "tool_calls"] {
        ev.insert(k.to_string(), true);
    }
    GateFacts { coverage_mode: "sample".into(), effective_mode: "content".into(), privacy_mode: "standard".into(), client_store_content: Some(true), content_readable: true, evidence: ev, unit: "answer_relevancy".into(), prompt_tokens: 2000, ..Default::default() }
}

#[test]
fn defaults_and_resolution_order() {
    let r = resolve_all(&BTreeMap::new(), &BTreeMap::new());
    let g = |n: &str| r.iter().find(|x| x.name == n).unwrap().clone();
    assert_eq!(g("coverage_mode").value, "sample");
    assert_eq!(g("coverage_sample_rate").value, "2");
    assert_eq!(g("budget_daily_usd").value, "1.00");
    let env: BTreeMap<String, String> = [("CC_EVAL_COVERAGE_MODE".to_string(), "off".to_string())].into();
    let stored: BTreeMap<String, String> = [("coverage_mode".to_string(), "all".to_string()), ("coverage_sample_rate".to_string(), "250".to_string())].into();
    let r = resolve_all(&env, &stored);
    let m = r.iter().find(|x| x.name == "coverage_mode").unwrap();
    assert_eq!((m.value.as_str(), m.source, m.locked), ("off", "env var", true));
    // an invalid stored value is skipped, never used
    assert_eq!(r.iter().find(|x| x.name == "coverage_sample_rate").unwrap().value, "2");
}

#[test]
fn validation_refuses_bad_values_with_reasons() {
    assert!(validate("coverage_mode", "everything").is_err());
    assert!(validate("coverage_sample_rate", "100.5").is_err());
    assert!(validate("coverage_sample_rate", "-1").is_err());
    assert_eq!(validate("coverage_sample_rate", "100"), Ok("100".to_string()));
    assert!(validate("worker_concurrency", "0").is_err());
    assert!(validate("worker_concurrency", "17").is_err());
    assert!(validate("worker_concurrency", "2.5").is_err());
    assert_eq!(validate("budget_monthly_usd", ""), Ok(String::new()));
    assert!(validate("coverage_sample_rate", "").is_err());
    assert!(validate("coverage_metrics", "faithfulness,bogus").is_err());
    assert_eq!(validate("coverage_metrics", "groundedness, faithfulness,groundedness"), Ok("groundedness,faithfulness".to_string()));
    assert!(validate("metric_overrides", "[1]").is_err());
    assert!(validate("metric_overrides", r#"{"nope":{"coverage":"off"}}"#).is_err());
    assert!(validate("metric_overrides", r#"{"faithfulness":{"coverage":"sometimes"}}"#).is_err());
    assert!(validate("metric_overrides", r#"{"faithfulness":{"coverage":"sample","sample_rate":101}}"#).is_err());
    assert_eq!(validate("nope", "x"), Err("not_editable".to_string()));
}

#[test]
fn all_needs_a_ceiling_or_a_confirmed_estimate() {
    let all = vals(&[("coverage_mode", "all"), ("budget_daily_usd", "")]);
    let e = check(&all, &ok());
    assert_eq!(e.len(), 1);
    assert!(e[0].starts_with("Evaluating every run needs a spend ceiling"));
    assert!(check(&vals(&[("coverage_mode", "all"), ("budget_daily_usd", "5")]), &ok()).is_empty());
    let c = vals(&[("coverage_mode", "all"), ("budget_daily_usd", ""), ("no_ceiling_confirmed", "on")]);
    assert!(check(&c, &ok())[0].contains("needs the acknowledged estimate"));
    let low = vals(&[("coverage_mode", "all"), ("budget_daily_usd", ""), ("no_ceiling_confirmed", "on"), ("no_ceiling_ack_usd", "9")]);
    assert_eq!(check(&low, &ok()), vec!["The acknowledged estimate $9.00 per day is below the current estimate $12.00 per day: read the new figure and confirm again.".to_string()]);
    let good = vals(&[("coverage_mode", "all"), ("budget_daily_usd", ""), ("no_ceiling_confirmed", "on"), ("no_ceiling_ack_usd", "12")]);
    assert!(check(&good, &ok()).is_empty());
}

#[test]
fn budget_sample_and_price_rules() {
    assert!(check(&vals(&[("coverage_mode", "budget"), ("budget_daily_usd", ""), ("budget_monthly_usd", "")]), &ok())[0].starts_with("Budget coverage needs an amount"));
    assert!(check(&vals(&[("coverage_mode", "budget"), ("budget_daily_usd", ""), ("budget_monthly_usd", "20")]), &ok()).is_empty());
    assert!(check(&vals(&[("coverage_mode", "sample"), ("coverage_sample_rate", "0")]), &ok())[0].starts_with("A sample rate of 0"));
    let unpriced = CheckContext { price_known: false, estimate_usd_per_day: None };
    assert!(check(&vals(&[]), &unpriced)[0].contains("price per million tokens"));
    assert!(check(&vals(&[("coverage_mode", "off")]), &unpriced).is_empty());
}

#[test]
fn per_metric_override_cannot_exceed_the_workspace() {
    let s = vals(&[("coverage_mode", "sample"), ("coverage_sample_rate", "10"), ("metric_overrides", r#"{"faithfulness":{"coverage":"sample","sample_rate":20}}"#)]);
    assert_eq!(check(&s, &ok()), vec!["faithfulness: sample rate 20% is above the workspace sample rate 10%; a metric can only be narrowed.".to_string()]);
    let all = vals(&[("coverage_mode", "sample"), ("metric_overrides", r#"{"faithfulness":{"coverage":"all"}}"#)]);
    assert!(check(&all, &ok())[0].contains("above the workspace coverage 'sample'"));
    let b = vals(&[("coverage_mode", "budget"), ("metric_overrides", r#"{"faithfulness":{"coverage":"sample","sample_rate":50},"plan_adherence":{"coverage":"off"}}"#)]);
    assert!(check(&b, &ok()).is_empty());
    assert_eq!(coverage_for(&b, "faithfulness"), ("sample".to_string(), 50.0));
    assert_eq!(coverage_for(&b, "plan_adherence").0, "off");
    assert_eq!(coverage_for(&b, "answer_relevancy").0, "budget");
}

#[test]
fn groundedness_and_faithfulness_share_one_unit() {
    assert_eq!(units_for(&["faithfulness", "groundedness", "answer_relevancy"]), vec!["faithfulness", "answer_relevancy"]);
    assert_eq!(units_for(&["groundedness"]), vec!["faithfulness"]);
    assert!(SELECTABLE.iter().all(|m| metric(m).is_some_and(|d| !d.needs.is_empty())));
}

#[test]
fn estimate_from_traffic_and_price_and_ceiling() {
    let f = EstimateFacts { runs_per_day: 1000.0, avg_evidence_chars: 6000.0, failed_share: 0.1, price: Some((0.10, 0.50)) };
    let v = vals(&[("coverage_mode", "all"), ("coverage_metrics", "answer_relevancy"), ("budget_daily_usd", "")]);
    let e = estimate(&v, &f).unwrap();
    // (6000+1200)/3 = 2400 tokens in, 150 out: 0.00024 + 0.000075 = 0.000315 per call, one call, 1000 runs
    assert!((e.usd_per_day - 0.315).abs() < 1e-9, "{}", e.usd_per_day);
    assert!(!e.capped);
    assert_eq!(e.headline, "About $0.32 per day at current traffic.");
    let s = vals(&[("coverage_mode", "sample"), ("coverage_sample_rate", "10"), ("coverage_metrics", "answer_relevancy"), ("always_include_failed", "off")]);
    assert!((estimate(&s, &f).unwrap().usd_per_day - 0.0315).abs() < 1e-9);
    let sf = vals(&[("coverage_mode", "sample"), ("coverage_sample_rate", "10"), ("coverage_metrics", "answer_relevancy")]);
    assert!((estimate(&sf, &f).unwrap().lines[0].fraction - 0.19).abs() < 1e-9);
    let cap = vals(&[("coverage_mode", "all"), ("coverage_metrics", "answer_relevancy"), ("budget_daily_usd", "0.10")]);
    let c = estimate(&cap, &f).unwrap();
    assert!(c.capped && (c.usd_per_day_capped - 0.10).abs() < 1e-9);
    assert!(c.headline.contains("holds it to $0.10"));
    let both = vals(&[("coverage_mode", "all"), ("coverage_metrics", "faithfulness,groundedness"), ("budget_daily_usd", "")]);
    assert_eq!(estimate(&both, &f).unwrap().lines.len(), 1);
    let tiny = estimate(&v, &EstimateFacts { runs_per_day: 1.0, ..f.clone() }).unwrap();
    assert_eq!(tiny.headline, "Under $0.01 per day at current traffic.");
    assert!(estimate(&v, &EstimateFacts { price: None, ..f }).is_err());
}

#[test]
fn long_prompt_tier_is_priced_but_never_run() {
    assert_eq!(price_at("anthropic", "claude-haiku-5-5", None, None, 50_000), Some((0.10, 0.50)));
    assert_eq!(price_at("anthropic", "claude-haiku-5-5", None, None, 100_001), Some((0.50, 2.50)));
    assert_eq!(price_at("anthropic", "claude-sonnet-5-5", None, None, 150_000), Some((2.0, 10.0)));
    assert_eq!(price_at("anthropic", "claude-mystery", None, None, 10), None);
    let mut f = gate_ok();
    f.prompt_tokens = 100_001;
    let g = gate(&f);
    assert!(!g.run && g.state == "skipped_too_large" && g.reason.starts_with("too_large"));
    f.prompt_tokens = 100_000;
    assert!(gate(&f).run);
}

#[test]
fn gates_in_order_with_exact_states() {
    assert!(gate(&gate_ok()).run);
    let g = |f: GateFacts| gate(&f);
    assert_eq!(g(GateFacts { coverage_mode: "off".into(), ..gate_ok() }).state, "skipped_coverage_off");
    assert_eq!(g(GateFacts { privacy_mode: "sealed".into(), ..gate_ok() }).state, "skipped_sealed");
    assert_eq!(g(GateFacts { privacy_mode: "encrypted".into(), ..gate_ok() }).state, "skipped_encrypted");
    assert_eq!(g(GateFacts { privacy_mode: "sealed".into(), effective_mode: "metadata".into(), ..gate_ok() }).state, "skipped_sealed");
    let md = g(GateFacts { effective_mode: "metadata".into(), ..gate_ok() });
    assert_eq!((md.run, md.state.as_str()), (false, "skipped_metadata"));
    assert_eq!(g(GateFacts { effective_mode: "off".into(), ..gate_ok() }).state, "skipped_metadata");
    assert_eq!(g(GateFacts { client_store_content: Some(false), ..gate_ok() }).state, "skipped_no_content");
    assert_eq!(g(GateFacts { client_store_content: None, ..gate_ok() }).state, "skipped_no_content");
    assert_eq!(g(GateFacts { content_readable: false, ..gate_ok() }).state, "skipped_no_content");
    let mut f = gate_ok();
    f.unit = "faithfulness".into();
    f.evidence.insert("retrieval_context".into(), false);
    let nm = gate(&f);
    assert_eq!((nm.state.as_str(), nm.reason.as_str()), ("skipped_not_measurable", "not_measurable_no_context"));
    let mut p = gate_ok();
    p.unit = "plan_adherence".into();
    p.evidence.insert("plan".into(), false);
    assert_eq!(gate(&p).reason, "not_measurable_no_plan");
}

#[test]
fn sampling_is_deterministic_nested_and_keeps_failed_and_minimum() {
    let v = vals(&[("coverage_mode", "sample"), ("coverage_sample_rate", "10"), ("coverage_metrics", "answer_relevancy"), ("min_per_agent", "1")]);
    let run = |id: &str, failed: bool, today: u32| plan_enqueue(&v, &RunFacts { run_id: id.into(), agent: "a".into(), failed, agent_enqueued_today: today });
    let hits = (0..2000).filter(|i| !run(&format!("r{i}"), false, 5).is_empty()).count();
    assert!((120..=280).contains(&hits), "10% of 2000 is about 200, got {hits}");
    assert_eq!(run("r7", false, 5), run("r7", false, 5));
    let miss = (0..2000).map(|i| format!("r{i}")).find(|id| run(id, false, 5).is_empty()).unwrap();
    assert_eq!(run(&miss, true, 5)[0].why, "failed");
    assert_eq!(run(&miss, false, 0)[0].why, "agent_minimum");
    let five = vals(&[("coverage_mode", "sample"), ("coverage_sample_rate", "5"), ("coverage_metrics", "answer_relevancy")]);
    for i in 0..500 {
        let f = RunFacts { run_id: format!("n{i}"), agent: String::new(), failed: false, agent_enqueued_today: 9 };
        if !plan_enqueue(&five, &f).is_empty() {
            assert!(!plan_enqueue(&v, &f).is_empty());
        }
    }
    assert_eq!(plan_enqueue(&vals(&[("coverage_mode", "all"), ("coverage_metrics", "answer_relevancy,completeness")]), &RunFacts { run_id: "x".into(), ..Default::default() }).len(), 2);
    assert!(plan_enqueue(&vals(&[("coverage_mode", "off")]), &RunFacts { run_id: "x".into(), failed: true, ..Default::default() }).is_empty());
    let o = vals(&[("coverage_mode", "all"), ("coverage_metrics", "faithfulness,groundedness,plan_adherence"), ("metric_overrides", r#"{"plan_adherence":{"coverage":"off"}}"#)]);
    let p = plan_enqueue(&o, &RunFacts { run_id: "x".into(), ..Default::default() });
    assert_eq!(p.len(), 1);
    assert_eq!(p[0].metrics, vec!["faithfulness", "groundedness"]);
}

#[test]
fn priority_orders() {
    let mk = |prio: &str| vals(&[("coverage_mode", "budget"), ("coverage_metrics", "answer_relevancy"), ("budget_priority", prio)]);
    let f = |failed: bool, today: u32| RunFacts { run_id: "x".into(), agent: "a".into(), failed, agent_enqueued_today: today };
    assert_eq!(plan_enqueue(&mk("newest_first"), &f(false, 50))[0].priority, 1);
    assert_eq!(plan_enqueue(&mk("failures_first"), &f(true, 50))[0].priority, 3);
    assert_eq!(plan_enqueue(&mk("failures_first"), &f(false, 50))[0].priority, 1);
    assert_eq!(plan_enqueue(&mk("stratified"), &f(false, 2))[0].priority, 3);
    assert_eq!(plan_enqueue(&mk("stratified"), &f(false, 50))[0].priority, 1);
}

#[test]
fn reservation_never_exceeds_the_ceiling() {
    let r = |spent: f64, held: f64, req: f64| reserve(&ReserveFacts { spent_today: spent, held_today: held, daily: Some(1.0), request: req, ..Default::default() });
    assert_eq!(r(0.0, 0.0, 1.0), (true, ""));
    assert_eq!(r(0.5, 0.4, 0.2), (false, "daily"));
    assert_eq!(r(0.5, 0.4, 0.1), (true, ""));
    let m = reserve(&ReserveFacts { spent_month: 9.9, monthly: Some(10.0), request: 0.2, ..Default::default() });
    assert_eq!(m, (false, "monthly"));
    assert_eq!(reserve(&ReserveFacts { spent_today: 1e9, request: 5.0, ..Default::default() }), (true, ""));
}

#[test]
fn retry_backoff_dead_letter_and_no_retry() {
    let r1 = retry(1, 5, "http_503", "j1");
    assert_eq!((r1.state.as_str(), r1.outage), ("queued", true));
    assert!((30..40).contains(&r1.delay_s));
    assert!((60..70).contains(&retry(2, 5, "network", "j1").delay_s));
    assert!(retry(8, 20, "http_429", "j1").delay_s <= 1809);
    assert_eq!(retry(5, 5, "http_500", "j1").state, "dead");
    assert_eq!(retry(1, 5, "http_401", "j1").state, "failed");
    assert_eq!(retry(1, 5, "url_refused", "j1").state, "failed");
    assert!(!retry(1, 5, "lost_claim", "j1").outage);
}

#[test]
fn backpressure_skips_old_low_priority_only() {
    let j = |id, priority, age_s| QueuedJob { id, priority, age_s };
    assert!(backpressure(&[j(1, 1, 100), j(2, 1, 800)], 900).is_empty());
    let mixed = [j(1, 3, 5000), j(2, 1, 5000), j(3, 1, 100), j(4, 2, 1000)];
    assert_eq!(backpressure(&mixed, 900), vec![2, 4]);
    assert_eq!(backpressure(&[j(1, 1, 1000), j(2, 1, 2000)], 900), vec![2]);
}

#[test]
fn pause_after_an_outage() {
    assert_eq!((pause_s(0), pause_s(2), pause_s(3), pause_s(4), pause_s(30)), (0, 0, 30, 60, 600));
    assert_eq!(prompt_tokens(2400, 600), 1000);
}
