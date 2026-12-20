//! Outcome evaluation (plan 2026-11-07): canonical datasets, hashes and run maths.
//!
//! Python and the bindings only call [`call_json`] (`eval_op`): every hash, score, aggregate,
//! comparison and gate verdict is computed here. Wire shapes are content-free except where a
//! caller sends its own text in (`parse_rubric.raw`, `reference_check.answer`).

pub mod compare;
pub mod dataset;
pub mod gate;
pub mod interop;
pub mod judges;
pub mod parity;
pub mod score;
pub mod simulate;

use std::collections::BTreeMap;

use serde_json::{json, Value};

use compare::{Comparison, GateResult};
use score::{MetricAgg, RefCheck, RubricParse, ScoreRow};

/// Default bootstrap seed when a caller gives none.
pub const DEFAULT_SEED: u64 = 20_261_107;
/// Default minimum pairs for a comparison verdict (plan: fewer than 10 is `too_few`).
pub const DEFAULT_MIN_PAIRS: u32 = 10;
/// Largest `call_json` input text for the maths ops: 64 MiB.
pub const MAX_OP_BYTES: usize = 64 << 20;

fn rows(v: Option<&Value>, what: &str) -> Result<Vec<ScoreRow>, String> {
    let arr = v.and_then(Value::as_array).ok_or_else(|| format!("'{what}' must be an array of score rows"))?;
    arr.iter()
        .map(|r| {
            let item_id = r.get("item_id").and_then(Value::as_str).ok_or("score row needs a string 'item_id'")?;
            let metric = r.get("metric").and_then(Value::as_str).ok_or("score row needs a string 'metric'")?;
            let value = match r.get("value") {
                None | Some(Value::Null) => None,
                Some(x) => Some(x.as_f64().ok_or("score row 'value' must be a number or null")?),
            };
            let code = r.get("code").and_then(Value::as_str).map(str::to_string);
            Ok(ScoreRow {
                item_id: item_id.into(),
                metric: metric.into(),
                unscored_code: value.is_none().then(|| code.unwrap_or_else(|| "unscored".into())),
                value,
            })
        })
        .collect::<Result<_, &str>>()
        .map_err(str::to_string)
}

fn num_map(v: Option<&Value>) -> Result<BTreeMap<String, f64>, String> {
    match v {
        None | Some(Value::Null) => Ok(BTreeMap::new()),
        Some(Value::Object(o)) => o
            .iter()
            .map(|(k, x)| {
                x.as_f64()
                    .filter(|f| f.is_finite())
                    .map(|f| (k.clone(), f))
                    .ok_or_else(|| format!("threshold '{k}' must be a finite number"))
            })
            .collect(),
        _ => Err("thresholds must be an object of name -> number".into()),
    }
}

fn opt_f64(v: &Value, k: &str) -> Result<Option<f64>, String> {
    match v.get(k) {
        None | Some(Value::Null) => Ok(None),
        Some(x) => x.as_f64().filter(|f| f.is_finite()).map(Some).ok_or_else(|| format!("'{k}' must be a finite number")),
    }
}

fn seed(v: &Value) -> u64 {
    v.get("seed").and_then(Value::as_u64).unwrap_or(DEFAULT_SEED)
}

fn opt_json(x: Option<f64>) -> Value {
    x.map_or(Value::Null, |f| json!(f))
}

fn agg_json(a: &MetricAgg) -> Value {
    json!({"metric": a.metric, "n": a.n, "unscored": a.unscored, "mean": opt_json(a.mean),
        "ci_low": opt_json(a.ci_low), "ci_high": opt_json(a.ci_high), "pass_rate": opt_json(a.pass_rate)})
}

fn cmp_json(c: &Comparison) -> Value {
    json!({"metric": c.metric, "paired_n": c.paired_n, "only_base": c.only_base, "only_cand": c.only_cand,
        "unscored_pairs": c.unscored_pairs, "mean_delta": c.mean_delta, "ci_low": c.ci_low, "ci_high": c.ci_high,
        "p_sign": c.p_sign, "verdict": c.verdict})
}

fn gate_json(g: &GateResult) -> Value {
    json!({"pass": g.pass, "reasons": g.reasons.iter().map(|r| json!({
        "metric": r.metric, "code": r.code, "message": r.message, "blocking": r.blocking})).collect::<Vec<_>>()})
}

fn parse_rubric(v: &Value) -> Result<Value, String> {
    let raw = v.get("raw").and_then(Value::as_str).ok_or("parse_rubric needs a string 'raw'")?;
    Ok(match score::parse_rubric_reply(raw) {
        RubricParse::Scored { score, reason } => {
            json!({"scored": true, "score": score, "value": score::normalise(score), "reason": reason})
        }
        RubricParse::Unscored { code, .. } => json!({"scored": false, "code": code}),
    })
}

fn reference_check(v: &Value) -> Result<Value, String> {
    let check = v.get("check").ok_or("reference_check needs 'check'")?;
    let answer = v.get("answer").and_then(Value::as_str).ok_or("reference_check needs a string 'answer'")?;
    Ok(match score::reference_check(check, answer) {
        RefCheck::Scored(value, reason) => json!({"scored": true, "value": value, "reason": reason}),
        RefCheck::Unmeasurable(code) => json!({"scored": false, "code": code}),
    })
}

fn aggregate(v: &Value) -> Result<Value, String> {
    let scores = rows(v.get("scores"), "scores")?;
    let aggs = score::aggregate(&scores, &num_map(v.get("thresholds"))?, seed(v));
    Ok(json!({"aggregates": aggs.iter().map(agg_json).collect::<Vec<_>>()}))
}

fn hash_of(v: &Value, k: &str) -> Result<String, String> {
    v.get(k).and_then(Value::as_str).map(str::to_string).ok_or_else(|| format!("'{k}' must be a string"))
}

fn min_pairs(v: &Value) -> u32 {
    v.get("min_pairs").and_then(Value::as_u64).map_or(DEFAULT_MIN_PAIRS, |n| u32::try_from(n).unwrap_or(u32::MAX))
}

fn compare_op(v: &Value) -> Result<Value, String> {
    let (b, c) = (rows(v.get("base"), "base")?, rows(v.get("cand"), "cand")?);
    let cmps = compare::compare(&hash_of(v, "base_hash")?, &b, &hash_of(v, "cand_hash")?, &c, min_pairs(v), seed(v))
        .map_err(|e| e.to_string())?;
    Ok(json!({"comparisons": cmps.iter().map(cmp_json).collect::<Vec<_>>()}))
}

/// One call for a report: aggregates of `scores`, optional comparison to `base` (needs
/// `dataset_hash` and `base_hash`) and the gate (`fail_under`, `per_metric_fail_under`,
/// `max_regression`). `thresholds` set each metric's pass threshold (`pass_rate`).
fn report(v: &Value) -> Result<Value, String> {
    let scores = rows(v.get("scores"), "scores")?;
    let thresholds = num_map(v.get("thresholds"))?;
    let s = seed(v);
    let aggs = score::aggregate(&scores, &thresholds, s);
    let cmps = match v.get("base") {
        None | Some(Value::Null) => None,
        Some(_) => {
            let base = rows(v.get("base"), "base")?;
            Some(
                compare::compare(&hash_of(v, "base_hash")?, &base, &hash_of(v, "dataset_hash")?, &scores, min_pairs(v), s)
                    .map_err(|e| e.to_string())?,
            )
        }
    };
    let per_metric = num_map(v.get("per_metric_fail_under"))?;
    let g = compare::gate(&aggs, cmps.as_deref(), opt_f64(v, "fail_under")?, &per_metric, opt_f64(v, "max_regression")?);
    Ok(json!({"aggregates": aggs.iter().map(agg_json).collect::<Vec<_>>(),
        "comparisons": cmps.as_ref().map(|c| c.iter().map(cmp_json).collect::<Vec<_>>()),
        "gate": gate_json(&g)}))
}

fn raw_of(v: &Value) -> Result<&str, String> {
    v.get("raw").and_then(Value::as_str).ok_or_else(|| "needs a string 'raw'".to_string())
}

fn verdict_name(v: rag::claims::Verdict) -> &'static str {
    match v {
        rag::claims::Verdict::Supported => "supported",
        rag::claims::Verdict::Contradicted => "contradicted",
        rag::claims::Verdict::NotFound => "not_found",
    }
}

/// `parse_claims`: the claim list of an extraction reply (`parsed: false` when there is none). Claim text is the
/// caller's own judge output; nothing else is echoed.
fn parse_claims_op(v: &Value) -> Result<Value, String> {
    Ok(match rag::claims::parse_claims(raw_of(v)?) {
        Some(c) => json!({"parsed": true, "claims": c.claims, "extracted": c.extracted}),
        None => json!({"parsed": false, "claims": [], "extracted": 0}),
    })
}

fn claim_verdict_op(v: &Value) -> Result<Value, String> {
    Ok(json!({"verdict": rag::claims::parse_verdict(raw_of(v)?).map(verdict_name)}))
}

/// `claim_score`: `verdicts` is a list of verdict names or nulls (an unparsed reply); `extracted` the claims listed.
fn claim_score_op(v: &Value) -> Result<Value, String> {
    let arr = v.get("verdicts").and_then(Value::as_array).ok_or("claim_score needs a 'verdicts' array")?;
    let verdicts: Vec<Option<rag::claims::Verdict>> = arr
        .iter()
        .map(|x| match x.as_str() {
            Some("supported") => Some(rag::claims::Verdict::Supported),
            Some("contradicted") => Some(rag::claims::Verdict::Contradicted),
            Some("not_found") => Some(rag::claims::Verdict::NotFound),
            _ => None,
        })
        .collect();
    let extracted = v.get("extracted").and_then(Value::as_u64).map_or(verdicts.len(), |n| n as usize);
    let s = rag::claims::score(&verdicts, extracted);
    Ok(json!({"total": s.total, "supported": s.supported, "contradicted": s.contradicted, "not_found": s.not_found,
        "unparsed": s.unparsed, "dropped_by_cap": s.dropped_by_cap,
        "faithfulness": opt_json(s.faithfulness), "hallucination": opt_json(s.hallucination)}))
}

fn str_list(v: &Value, k: &str) -> Vec<String> {
    v.get(k).and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect()).unwrap_or_default()
}

/// `retrieval`: precision@k, recall, MRR and nDCG from `retrieved` ids and `relevant` ids (all `null` when no relevant id
/// is labelled), or precision@k only from judged per-chunk `flags` (recall, MRR and nDCG are then `null`).
fn retrieval_op(v: &Value) -> Result<Value, String> {
    let k = v.get("k").and_then(Value::as_u64).map_or(usize::MAX, |n| n as usize);
    if let Some(flags) = v.get("flags").and_then(Value::as_array) {
        let f: Vec<bool> = flags.iter().map(|x| x.as_bool().unwrap_or(false)).collect();
        return Ok(json!({"precision": opt_json(rag::retrieval::context_precision_from_flags(&f, k)),
            "recall": null, "mrr": null, "ndcg": null}));
    }
    let retrieved = str_list(v, "retrieved");
    let relevant: std::collections::BTreeSet<String> = str_list(v, "relevant").into_iter().collect();
    Ok(json!({"precision": opt_json(rag::retrieval::context_precision_at_k(&retrieved, &relevant, k)),
        "recall": opt_json(rag::retrieval::context_recall(&retrieved, &relevant)),
        "mrr": opt_json(rag::retrieval::mrr(&retrieved, &relevant)),
        "ndcg": opt_json(rag::retrieval::ndcg_at_k(&retrieved, &relevant, k))}))
}

fn expected_tools(v: &Value) -> Result<Vec<agent::ExpectedTool>, String> {
    serde_json::from_value(v.get("expected").cloned().unwrap_or(json!([]))).map_err(|e| format!("bad 'expected' tools: {e}"))
}

/// `tool_calls`: expected tools vs `actual` calls (`[{name, args?}]`), `mode` exact|subset (default)|ordered. An optional
/// `loop_detected` (the trace's own loop signal, from the CBE tool evaluation) is passed through as `loop_reported`.
fn tool_calls_op(v: &Value) -> Result<Value, String> {
    let mode = match v.get("mode").and_then(Value::as_str).unwrap_or("subset") {
        "exact" => agent::Mode::Exact,
        "subset" => agent::Mode::Subset,
        "ordered" => agent::Mode::Ordered,
        m => return Err(format!("unknown tool-call mode '{m}'")),
    };
    let actual: Vec<agent::ToolCall> = v
        .get("actual")
        .and_then(Value::as_array)
        .ok_or("tool_calls needs an 'actual' array")?
        .iter()
        .map(|c| {
            let name = c.get("name").and_then(Value::as_str).ok_or("each actual call needs a string 'name'")?;
            Ok(agent::ToolCall { name: name.into(), args: c.get("args").filter(|a| !a.is_null()).cloned() })
        })
        .collect::<Result<_, &str>>()
        .map_err(str::to_string)?;
    let sc = agent::tool_call_correctness(&expected_tools(v)?, &actual, mode);
    Ok(json!({"score": opt_json(sc.score), "ok": sc.ok, "missing": sc.missing, "unexpected": sc.unexpected,
        "arg_mismatches": sc.arg_mismatches.iter().map(|m| json!({"tool": m.tool, "arg": m.arg})).collect::<Vec<_>>(),
        "loop_reported": v.get("loop_detected").filter(|x| x.is_boolean()).cloned().unwrap_or(Value::Null)}))
}

fn trajectory_op(v: &Value) -> Result<Value, String> {
    Ok(json!({"score": opt_json(agent::trajectory_match(&str_list(v, "expected"), &str_list(v, "actual")))}))
}

fn step_efficiency_op(v: &Value) -> Result<Value, String> {
    let n = |k: &str| v.get(k).and_then(Value::as_u64).map_or(0, |x| u32::try_from(x).unwrap_or(u32::MAX));
    Ok(json!({"score": opt_json(agent::step_efficiency(n("expected"), n("actual")))}))
}

/// `drift`: `rows` of `{client, agent, metric, recent, value}` (judged production scores; `recent` true for the last
/// window), optional `min_samples` (20) and `threshold_points` (10). Alerts, the checked / insufficient group counts and
/// the per-client row counts (which sum to the rows used).
fn drift_op(v: &Value) -> Result<Value, String> {
    let arr = v.get("rows").and_then(Value::as_array).ok_or("drift needs a 'rows' array")?;
    let rows: Vec<drift::DriftRow> = arr
        .iter()
        .map(|r| {
            let s = |k: &str| r.get(k).and_then(Value::as_str).map(str::to_string).ok_or(format!("drift row needs a string '{k}'"));
            Ok(drift::DriftRow {
                client: r.get("client").and_then(Value::as_str).unwrap_or("").to_string(),
                agent: s("agent")?,
                metric: s("metric")?,
                recent: r.get("recent").and_then(Value::as_bool).ok_or("drift row needs a boolean 'recent'")?,
                value: r.get("value").and_then(Value::as_f64).ok_or("drift row needs a numeric 'value'")?,
            })
        })
        .collect::<Result<_, String>>()?;
    let mut cfg = drift::DriftCfg::default();
    if let Some(n) = v.get("min_samples").and_then(Value::as_u64) {
        cfg.min_samples = u32::try_from(n).unwrap_or(u32::MAX);
    }
    if let Some(t) = opt_f64(v, "threshold_points")? {
        cfg.threshold_points = t;
    }
    let d = drift::detect(&rows, &cfg);
    Ok(json!({"alerts": d.alerts.iter().map(|a| json!({"client": a.client, "agent": a.agent, "metric": a.metric,
        "recent_mean": a.recent_mean, "baseline_mean": a.baseline_mean, "delta_points": a.delta_points,
        "recent_n": a.recent_n, "baseline_n": a.baseline_n})).collect::<Vec<_>>(),
        "groups_checked": d.groups_checked, "groups_insufficient": d.groups_insufficient, "rows_per_client": d.rows_per_client}))
}

fn kind_of(v: &Value) -> Result<calibrate::Kind, String> {
    match v.as_str() {
        Some("binary") => Ok(calibrate::Kind::Binary),
        Some("ordinal") => Ok(calibrate::Kind::Ordinal),
        _ => Err("'kind' must be 'binary' or 'ordinal'".into()),
    }
}

fn label_rows(v: &Value) -> Result<Vec<calibrate::LabelRow>, String> {
    let arr = v.get("rows").and_then(Value::as_array).ok_or("needs a 'rows' array")?;
    arr.iter()
        .map(|r| {
            let s = |k: &str| r.get(k).and_then(Value::as_str).map(str::to_string).ok_or(format!("label row needs a string '{k}'"));
            let n = |k: &str| r.get(k).and_then(Value::as_u64).map(|x| u8::try_from(x).unwrap_or(u8::MAX)).ok_or(format!("label row needs a number '{k}'"));
            Ok(calibrate::LabelRow {
                metric: s("metric")?,
                rubric_version: r.get("rubric_version").and_then(Value::as_u64).map(|x| u32::try_from(x).unwrap_or(u32::MAX)).ok_or("label row needs 'rubric_version'")?,
                judge_model: s("judge_model")?,
                kind: kind_of(r.get("kind").unwrap_or(&Value::Null))?,
                judge: n("judge")?,
                human: n("human")?,
            })
        })
        .collect()
}

fn cal_json(c: &calibrate::Calibration) -> Value {
    json!({"metric": c.metric, "rubric_version": c.rubric_version, "judge_model": c.judge_model, "n": c.n,
        "raw_agreement": opt_json(c.raw_agreement), "kappa": opt_json(c.kappa), "kappa_reason": c.kappa_reason, "status": c.status,
        "confusion": c.confusion.iter().map(|(j, h, n)| json!({"judge": j, "human": h, "count": n})).collect::<Vec<_>>()})
}

/// `calibration`: label rows -> one calibration per (metric, rubric version, judge model), with the bars used.
fn calibration_op(v: &Value) -> Result<Value, String> {
    let groups = calibrate::calibration(&label_rows(v)?);
    Ok(json!({"groups": groups.iter().map(cal_json).collect::<Vec<_>>(),
        "min_labels": calibrate::MIN_LABELS, "kappa_bar": calibrate::KAPPA_BAR}))
}

/// `judge_status`: the calibration of one (metric, rubric version, judge model); a group with no labels is `too_few_labels`.
fn judge_status_op(v: &Value) -> Result<Value, String> {
    let all = calibrate::calibration(&label_rows(v)?);
    let metric = v.get("metric").and_then(Value::as_str).ok_or("needs a string 'metric'")?;
    let ver = v.get("rubric_version").and_then(Value::as_u64).ok_or("needs 'rubric_version'")?;
    let model = v.get("judge_model").and_then(Value::as_str).ok_or("needs a string 'judge_model'")?;
    Ok(cal_json(&calibrate::status_for(&all, metric, u32::try_from(ver).unwrap_or(u32::MAX), model)))
}

/// `judge_label`: the label a stored score maps to (`label: null` when it has none).
fn judge_label_op(v: &Value) -> Result<Value, String> {
    let kind = kind_of(v.get("kind").unwrap_or(&Value::Null))?;
    let score = v.get("score").and_then(Value::as_f64).ok_or("needs a numeric 'score'")?;
    let pass = v.get("pass").and_then(Value::as_bool);
    Ok(json!({"label": calibrate::judge_label(kind, score, pass)}))
}

/// `sample_batch`: `traces` of `{id, client, agent}`, optional `rate` (0.02), `day_cap` (200), `day_count` already judged
/// today (0) and `done_groups` (`[[client, agent], ...]` that already had a trace today). The ids to judge, the same
/// whatever the order of `traces`.
fn sample_batch_op(v: &Value) -> Result<Value, String> {
    let arr = v.get("traces").and_then(Value::as_array).ok_or("sample_batch needs a 'traces' array")?;
    let cands: Vec<sample::Candidate> = arr
        .iter()
        .map(|t| {
            let s = |k: &str| t.get(k).and_then(Value::as_str).map(str::to_string);
            Ok(sample::Candidate { id: s("id").ok_or("trace needs a string 'id'")?, client: s("client").unwrap_or_default(), agent: s("agent").unwrap_or_default() })
        })
        .collect::<Result<_, &str>>()
        .map_err(str::to_string)?;
    let rate = opt_f64(v, "rate")?.unwrap_or(sample::DEFAULT_RATE);
    let cap = v.get("day_cap").and_then(Value::as_u64).map_or(sample::DEFAULT_DAY_CAP, |n| u32::try_from(n).unwrap_or(u32::MAX));
    let count = v.get("day_count").and_then(Value::as_u64).map_or(0, |n| u32::try_from(n).unwrap_or(u32::MAX));
    let done: std::collections::BTreeSet<(String, String)> = v
        .get("done_groups")
        .and_then(Value::as_array)
        .map(|g| g.iter().filter_map(|p| Some((p.get(0)?.as_str()?.to_string(), p.get(1)?.as_str()?.to_string()))).collect())
        .unwrap_or_default();
    Ok(json!({"selected": sample::select_batch(&cands, rate, count, cap, &done), "rate": rate, "day_cap": cap}))
}

/// Default pass threshold for a metric with none set (Decision 2).
pub const DEFAULT_THRESHOLD: f64 = 0.5;

/// `pass`: one score against its threshold. `value: null` (unscored) has no verdict (`pass: null`).
fn pass_op(v: &Value) -> Result<Value, String> {
    let t = opt_f64(v, "threshold")?.unwrap_or(DEFAULT_THRESHOLD);
    Ok(match opt_f64(v, "value")? {
        Some(x) => json!({"pass": x >= t, "threshold": t}),
        None => json!({"pass": null, "threshold": t}),
    })
}

/// Dispatch for `eval_op(op, payload)`. Dataset ops (`validate`, `set_hash`, `to_jsonl`,
/// `header`) go to [`dataset::call_json`]; maths ops: `parse_rubric`, `reference_check`,
/// `aggregate`, `compare`, `report`.
pub fn call_json(op: &str, input: &str) -> Result<String, String> {
    if matches!(op, "validate" | "set_hash" | "to_jsonl" | "header") {
        return dataset::call_json(op, input);
    }
    if input.len() > MAX_OP_BYTES {
        return Err(format!("input larger than {MAX_OP_BYTES} bytes"));
    }
    let v: Value = serde_json::from_str(input).map_err(|e| format!("invalid JSON: {e}"))?;
    let out = match op {
        "parse_rubric" => parse_rubric(&v)?,
        "reference_check" => reference_check(&v)?,
        "aggregate" => aggregate(&v)?,
        "compare" => compare_op(&v)?,
        "report" => report(&v)?,
        "pass" => pass_op(&v)?,
        "parse_claims" => parse_claims_op(&v)?,
        "claim_verdict" => claim_verdict_op(&v)?,
        "claim_score" => claim_score_op(&v)?,
        "retrieval" => retrieval_op(&v)?,
        "drift" => drift_op(&v)?,
        "sample_batch" => sample_batch_op(&v)?,
        "calibration" => calibration_op(&v)?,
        "judge_status" => judge_status_op(&v)?,
        "judge_label" => judge_label_op(&v)?,
        "neutralise" => json!({"texts": str_list(&v, "texts").iter().map(|t| rag::claims::neutralise(t)).collect::<Vec<_>>()}),
        "tool_calls" => tool_calls_op(&v)?,
        "trajectory" => trajectory_op(&v)?,
        "step_efficiency" => step_efficiency_op(&v)?,
        "deepeval_run" => interop::deepeval_run(&v)?,
        "deepeval_summary" => interop::deepeval_summary(&v),
        "export_rows" => interop::export_rows(&v)?,
        "export_formats" => json!({"formats": interop::export_formats()}),
        "parity" => parity::parity(&v)?,
        "sim_next" => simulate::next_op(&v)?,
        "sim_check" => simulate::check_op(&v)?,
        "gate" => gate::run(&v)?,
        "gate_policy" => gate::policy_op(&v)?,
        _ => return Err(format!("unknown eval op '{op}'")),
    };
    Ok(out.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn call(op: &str, v: Value) -> Result<Value, String> {
        call_json(op, &v.to_string()).map(|s| serde_json::from_str(&s).unwrap())
    }

    #[test]
    fn parse_rubric_and_reference_check_round_trip() {
        let r = call("parse_rubric", json!({"raw": "ok {\"score\": 4, \"reason\": \"fine\"}"})).unwrap();
        assert_eq!((r["scored"].clone(), r["value"].clone()), (json!(true), json!(0.75)));
        let r = call("parse_rubric", json!({"raw": "no verdict"})).unwrap();
        assert_eq!((r["scored"].clone(), r["code"].clone()), (json!(false), json!("no_json_score")));
        assert!(r.get("raw").is_none(), "raw reply text must not be echoed");
        let r = call("reference_check", json!({"check": {"type": "exact", "expected": "a"}, "answer": "a"})).unwrap();
        assert_eq!(r["value"], json!(1.0));
        let r = call("reference_check", json!({"check": {"type": "nope"}, "answer": "a"})).unwrap();
        assert_eq!(r["scored"], json!(false));
    }

    #[test]
    fn report_aggregates_compares_and_gates() {
        let mk = |d: f64| {
            (0..20).map(|i| json!({"item_id": format!("i{i}"), "metric": "m", "value": 0.8 + d})).collect::<Vec<_>>()
        };
        let r = call(
            "report",
            json!({"scores": mk(-0.2), "base": mk(0.0), "base_hash": "h", "dataset_hash": "h",
                "max_regression": 0.05, "fail_under": 0.5}),
        )
        .unwrap();
        assert_eq!(r["comparisons"][0]["verdict"], json!("worse"));
        assert_eq!(r["gate"]["pass"], json!(false));
        assert_eq!(r["aggregates"][0]["n"], json!(20));
        let e = call("report", json!({"scores": mk(0.0), "base": mk(0.0), "base_hash": "a", "dataset_hash": "b"})).unwrap_err();
        assert!(e.starts_with("dataset_mismatch"), "{e}");
        let r = call("report", json!({"scores": mk(0.0)})).unwrap();
        assert!(r["comparisons"].is_null() && r["gate"]["pass"] == json!(true));
    }

    #[test]
    fn bad_input_is_an_error_not_a_panic() {
        assert!(call("aggregate", json!({"scores": [{"item_id": 1}]})).is_err());
        assert!(call("aggregate", json!({"scores": [], "thresholds": [1]})).is_err());
        assert!(call("nope", json!({})).unwrap_err().contains("unknown eval op"));
        assert!(call_json("aggregate", "{").is_err());
    }

    #[test]
    fn pass_op_uses_threshold_default_and_unscored_has_no_verdict() {
        assert_eq!(call("pass", json!({"value": 0.5})).unwrap()["pass"], json!(true));
        assert_eq!(call("pass", json!({"value": 0.49})).unwrap()["pass"], json!(false));
        assert_eq!(call("pass", json!({"value": 0.7, "threshold": 0.8})).unwrap()["pass"], json!(false));
        assert_eq!(call("pass", json!({"value": null})).unwrap()["pass"], Value::Null);
        assert!(call_json("pass", r#"{"value":"x"}"#).is_err());
    }

    #[test]
    fn rag_ops_round_trip() {
        let c = call("parse_claims", json!({"raw": "{\"claims\": [\"a\", \"b\"]}"})).unwrap();
        assert_eq!((c["claims"].clone(), c["extracted"].clone()), (json!(["a", "b"]), json!(2)));
        assert_eq!(call("parse_claims", json!({"raw": "nothing"})).unwrap()["parsed"], json!(false));
        assert_eq!(call("claim_verdict", json!({"raw": "{\"verdict\":\"supported\"}"})).unwrap()["verdict"], json!("supported"));
        assert_eq!(call("claim_verdict", json!({"raw": "meh"})).unwrap()["verdict"], Value::Null);
        let s = call("claim_score", json!({"verdicts": ["supported", "supported", "supported", "not_found"], "extracted": 4})).unwrap();
        assert_eq!((s["faithfulness"].clone(), s["hallucination"].clone()), (json!(0.75), json!(0.0)));
        let s = call("claim_score", json!({"verdicts": [], "extracted": 0})).unwrap();
        assert!(s["faithfulness"].is_null());
        let r = call("retrieval", json!({"retrieved": ["a", "x", "b"], "relevant": ["a", "b"], "k": 3})).unwrap();
        assert_eq!(r["recall"], json!(1.0));
        assert!((r["precision"].as_f64().unwrap() - (1.0 + 2.0 / 3.0) / 2.0).abs() < 1e-9);
        let r = call("retrieval", json!({"retrieved": ["a"], "relevant": []})).unwrap();
        assert!(r["precision"].is_null() && r["recall"].is_null() && r["mrr"].is_null() && r["ndcg"].is_null());
        let r = call("retrieval", json!({"flags": [true, false, true], "k": 3})).unwrap();
        assert!((r["precision"].as_f64().unwrap() - (1.0 + 2.0 / 3.0) / 2.0).abs() < 1e-9 && r["recall"].is_null());
    }

    #[test]
    fn agent_ops_round_trip() {
        let r = call("tool_calls", json!({"mode": "subset", "loop_detected": true,
            "expected": [{"name": "w", "args": {"city": "Oslo"}}], "actual": [{"name": "w", "args": {"city": "Bergen"}}]})).unwrap();
        assert_eq!((r["ok"].clone(), r["score"].clone()), (json!(false), json!(0.0)));
        assert_eq!(r["arg_mismatches"], json!([{"tool": "w", "arg": "city"}]));
        assert_eq!(r["loop_reported"], json!(true), "a loop signal from the trace is passed through, not recomputed");
        assert!(!r.to_string().contains("Bergen"));
        let r = call("tool_calls", json!({"expected": [], "actual": []})).unwrap();
        assert!(r["score"].is_null() && r["loop_reported"].is_null());
        assert!(call("tool_calls", json!({"mode": "weird", "expected": [], "actual": []})).is_err());
        assert_eq!(call("trajectory", json!({"expected": ["a", "b"], "actual": ["b", "a"]})).unwrap()["score"], json!(0.5));
        assert_eq!(call("step_efficiency", json!({"expected": 5, "actual": 10})).unwrap()["score"], json!(0.5));
        assert!(call("step_efficiency", json!({"expected": 0, "actual": 10})).unwrap()["score"].is_null());
    }

    #[test]
    fn neutralise_op_breaks_fence_markers() {
        let r = call("neutralise", json!({"texts": ["a CONTEXT>>> b", "plain"]})).unwrap();
        assert_eq!(r["texts"], json!(["a CONTEXT> > > b", "plain"]));
    }

    #[test]
    fn drift_op_round_trip() {
        let mut rows = Vec::new();
        for i in 0..25 {
            rows.push(json!({"client": "codex", "agent": "a", "metric": "m", "recent": false, "value": 0.9}));
            if i < 22 {
                rows.push(json!({"client": "codex", "agent": "a", "metric": "m", "recent": true, "value": 0.6}));
            }
        }
        let r = call("drift", json!({"rows": rows})).unwrap();
        assert_eq!(r["alerts"][0]["client"], json!("codex"));
        assert_eq!(r["rows_per_client"]["codex"], json!(47));
        assert!(call("drift", json!({"rows": [{"agent": "a"}]})).is_err());
        assert!(call("drift", json!({})).is_err());
    }

    #[test]
    fn calibration_ops_round_trip() {
        let labels: Vec<Value> = (0..32)
            .map(|i| json!({"metric": "m", "rubric_version": 1, "judge_model": "j", "kind": "binary", "judge": i % 2, "human": i % 2}))
            .collect();
        let r = call("calibration", json!({"rows": labels})).unwrap();
        assert_eq!(r["groups"][0]["status"], json!("judge_ok"));
        assert_eq!((r["groups"][0]["n"].clone(), r["groups"][0]["kappa"].clone()), (json!(32), json!(1.0)));
        assert_eq!((r["min_labels"].clone(), r["kappa_bar"].clone()), (json!(30), json!(0.6)));
        let st = call("judge_status", json!({"rows": labels, "metric": "m", "rubric_version": 2, "judge_model": "j"})).unwrap();
        assert_eq!((st["status"].clone(), st["n"].clone()), (json!("too_few_labels"), json!(0)));
        assert_eq!(call("judge_label", json!({"kind": "ordinal", "score": 0.75})).unwrap()["label"], json!(4));
        assert_eq!(call("judge_label", json!({"kind": "binary", "score": 0.9, "pass": true})).unwrap()["label"], json!(1));
        assert!(call("judge_label", json!({"kind": "binary", "score": 0.9})).unwrap()["label"].is_null());
        assert!(call("calibration", json!({"rows": [{"metric": "m"}]})).is_err());
        assert!(call("judge_label", json!({"kind": "weird", "score": 1})).is_err());
    }

    #[test]
    fn sample_batch_op_is_deterministic_and_bounded() {
        let traces: Vec<Value> = (0..300).map(|i| json!({"id": format!("t{i}"), "client": if i % 2 == 0 { "codex" } else { "claude_code" }, "agent": "a"})).collect();
        let mut rev = traces.clone();
        rev.reverse();
        let a = call("sample_batch", json!({"traces": traces, "rate": 0.1, "day_cap": 20})).unwrap();
        let b = call("sample_batch", json!({"traces": rev, "rate": 0.1, "day_cap": 20})).unwrap();
        assert_eq!(a["selected"], b["selected"]);
        assert!(a["selected"].as_array().unwrap().len() <= 20 && !a["selected"].as_array().unwrap().is_empty());
        let floor = call("sample_batch", json!({"traces": traces, "rate": 0.0, "day_cap": 200})).unwrap();
        assert_eq!(floor["selected"].as_array().unwrap().len(), 2, "one per client and agent");
        let done = call("sample_batch", json!({"traces": traces, "rate": 0.0, "day_count": 0, "done_groups": [["codex", "a"]]})).unwrap();
        assert_eq!(done["selected"].as_array().unwrap().len(), 1);
        let defaults = call("sample_batch", json!({"traces": traces})).unwrap();
        assert!(defaults["rate"] == json!(0.02) && defaults["day_cap"] == json!(200));
        assert!(call("sample_batch", json!({"traces": [{"client": "x"}]})).is_err());
        assert!(call("sample_batch", json!({})).is_err());
    }

    #[test]
    fn dataset_ops_still_dispatch() {
        let r = call("set_hash", json!({"items": [{"item_id": "a", "input": "x"}]})).unwrap();
        assert_eq!(r["count"], json!(1));
    }
}

pub mod rag;

pub mod agent;

pub mod drift;

pub mod calibrate;

pub mod sample;
