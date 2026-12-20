//! The Agentic quality panel (Quality > Results): which group each figure belongs to, its tone, its definition and where its
//! numbers can be checked. One threshold table lives here; the dashboard draws what this returns and decides nothing.
//!
//! Groups: `measured` (has a value and n > 0), `needs_content` (a figure that only content judging produces, while the
//! judging mode is not `content`: one banner states the single reason) and `not_recorded` (no data for another reason, each with
//! its own reason and what would produce it).

#![allow(missing_docs)]

use serde::{Deserialize, Serialize};

/// Green at or above `good`, amber at or above `ok`, red below. Shares of 0..1.
pub struct Threshold {
    pub metric: &'static str,
    pub good: f64,
    pub ok: f64,
}

/// The one threshold table. A metric not listed has no threshold and gets no tone.
pub const THRESHOLDS: &[Threshold] = &[
    Threshold { metric: "tool_success", good: 0.95, ok: 0.85 },
    Threshold { metric: "tool_call_validity", good: 0.95, ok: 0.85 },
    Threshold { metric: "no_rework", good: 0.95, ok: 0.85 },
    Threshold { metric: "cache_read_share", good: 0.60, ok: 0.30 },
    Threshold { metric: "prompt_clarity", good: 0.70, ok: 0.50 },
    Threshold { metric: "plan_adherence", good: 0.80, ok: 0.60 },
    Threshold { metric: "task_completion", good: 0.80, ok: 0.60 },
    Threshold { metric: "answer_relevancy", good: 0.80, ok: 0.60 },
    Threshold { metric: "tool_call_correctness", good: 0.90, ok: 0.70 },
];

/// `green`, `amber` or `red` for a value of a metric with a threshold; None when the metric has none.
pub fn tone(metric: &str, value: f64) -> Option<&'static str> {
    let t = THRESHOLDS.iter().find(|t| t.metric == metric)?;
    Some(if value >= t.good { "green" } else if value >= t.ok { "amber" } else { "red" })
}

/// Metrics that only a content-mode judging pass produces.
pub const NEEDS_CONTENT: &[&str] = &["plan_adherence", "task_completion", "answer_relevancy"];

/// What a figure is and, when it can be empty, what would produce it.
struct Info {
    metric: &'static str,
    definition: &'static str,
    produced_by: &'static str,
    to: &'static str,
    drill: &'static str,
}

const JUDGED_DRILL: &str = "Judged scores per client and agent are in the table below on this page.";

const INFO: &[Info] = &[
    Info { metric: "tool_success", to: "/runs",
        definition: "Share of tool calls (tool spans with a recorded outcome) that did not fail. A call fails when its span is marked not completed or carries error patterns. n = tool calls.",
        produced_by: "Tool spans with a recorded outcome.",
        drill: "The Runs page counts per session, not per tool call: open a session's Warnings tab for its failed calls. Totals there are per run, so they will not equal this per-call n." },
    Info { metric: "cache_read_share", to: "/cost",
        definition: "Cache-read tokens divided by all input-side tokens (fresh input + cache reads + cache writes) of runs with at least one request. n = runs.",
        produced_by: "Runs with requests.",
        drill: "Cost and savings shows token totals; for the same window its cache-read and input token sums are the numerator and denominator of this share." },
    Info { metric: "prompt_clarity", to: "/settings/evaluation",
        definition: "Average clarity score (0-100, shown as a percent) that a small local model gave to prompts at the proxy; n = prompts scored. It is a separate judge from session-content judging, so it runs even in metadata mode, and it is marked judged because a model scored it. Higher is clearer; below 50% is red.",
        produced_by: "The local clarity judge scoring prompts (Settings > Evaluation shows whether it is running).",
        drill: "Settings > Evaluation shows the clarity judge state; per-prompt scores are not listed on a page yet." },
    Info { metric: "tool_call_validity", to: "/runs",
        definition: "Valid tool calls divided by tool calls, where a call is valid when its arguments passed the tool's schema. n = tool calls.",
        produced_by: "Spans carrying tool_calls_total and tool_calls_valid. Only the SDK observer (cc-observe) writes these counts; tool spans captured by the proxy record success or failure only, so there is nothing to count.",
        drill: "" },
    Info { metric: "no_rework", to: "/runs",
        definition: "1 minus the share of tool calls the quality monitor flagged as rework (a call repeated after it was already made). n = calls the monitor saw.",
        produced_by: "The quality monitor with its canary arm running (it records hourly call and rework counts). Compression's quality_score is a token ratio, not a rework signal, so it is not used.",
        drill: "" },
    Info { metric: "plan_adherence", to: "/quality/results#eval-production",
        definition: "A judge model's 1-5 rubric score of how closely the session followed its plan, divided by 5. n = judged sessions.",
        produced_by: "Content judging of sampled sessions.", drill: JUDGED_DRILL },
    Info { metric: "task_completion", to: "/quality/results#eval-production",
        definition: "A judge model's 1-5 rubric score of whether the session completed its task, divided by 5. n = judged sessions.",
        produced_by: "Content judging of sampled sessions.", drill: JUDGED_DRILL },
    Info { metric: "answer_relevancy", to: "/quality/results#eval-production",
        definition: "A judge model's 1-5 rubric score of how relevant the answer was to the question, divided by 5. n = judged sessions.",
        produced_by: "Content judging of sampled sessions.", drill: JUDGED_DRILL },
];

/// One figure as the server read it.
#[derive(Debug, Clone, Deserialize)]
pub struct MetricIn {
    pub metric: String,
    #[serde(default)]
    pub value: Option<f64>,
    #[serde(default)]
    pub n: u64,
    #[serde(default)]
    pub reason: String,
}

/// What the panel adds to a figure.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Facts {
    pub metric: String,
    pub group: &'static str,
    pub tone: Option<&'static str>,
    pub bar_pct: Option<u32>,
    pub definition: String,
    pub produced_by: String,
    pub drill_to: String,
    pub drill_note: String,
}

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Banner {
    pub reason: String,
    pub to: &'static str,
    pub link_label: &'static str,
}

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Panel {
    pub facts: Vec<Facts>,
    pub banner: Option<Banner>,
    pub nothing_measured: bool,
    pub empty_line: &'static str,
}

fn info(metric: &str) -> Option<&'static Info> {
    INFO.iter().find(|i| i.metric == metric)
}

/// Group, tone, bar, definition and drill-down of every figure for the judging `mode` (`off`, `metadata`, `content`).
pub fn assess(metrics: &[MetricIn], mode: &str) -> Panel {
    let mut facts = Vec::with_capacity(metrics.len());
    for m in metrics {
        let has = m.value.is_some() && m.n > 0;
        let group = if has {
            "measured"
        } else if NEEDS_CONTENT.contains(&m.metric.as_str()) && mode != "content" {
            "needs_content"
        } else {
            "not_recorded"
        };
        let i = info(&m.metric);
        facts.push(Facts {
            metric: m.metric.clone(),
            group,
            tone: if has { m.value.and_then(|v| tone(&m.metric, v)) } else { None },
            bar_pct: if has { m.value.map(|v| (v.clamp(0.0, 1.0) * 100.0).round() as u32) } else { None },
            definition: i.map(|i| i.definition).unwrap_or("").to_string(),
            produced_by: i.map(|i| i.produced_by).unwrap_or("").to_string(),
            drill_to: i.map(|i| i.to).unwrap_or("/quality/results").to_string(),
            drill_note: i.map(|i| i.drill).unwrap_or("").to_string(),
        });
    }
    let any_needs = facts.iter().any(|f| f.group == "needs_content");
    let banner = any_needs.then(|| Banner {
        reason: if mode == "off" {
            "Evaluation judging is off, so no session content is scored.".into()
        } else {
            "Judging is in metadata mode, so no session content is scored.".into()
        },
        to: "/settings/evaluation",
        link_label: "Settings > Evaluation",
    });
    let nothing_measured = !facts.iter().any(|f| f.group == "measured");
    Panel { facts, banner, nothing_measured, empty_line: "Nothing is measured in this window yet. Run some sessions through the proxy and the counted figures appear here." }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn m(metric: &str, value: Option<f64>, n: u64) -> MetricIn {
        MetricIn { metric: metric.into(), value, n, reason: String::new() }
    }

    #[test]
    fn tone_follows_the_table() {
        assert_eq!(tone("tool_success", 0.95), Some("green"));
        assert_eq!(tone("tool_success", 0.90), Some("amber"));
        assert_eq!(tone("tool_success", 0.50), Some("red"));
        assert_eq!(tone("cache_read_share", 0.98), Some("green"));
        assert_eq!(tone("prompt_clarity", 0.08), Some("red"));
        assert_eq!(tone("step_efficiency", 0.5), None);
    }

    #[test]
    fn thresholds_are_ordered() {
        assert!(THRESHOLDS.iter().all(|t| t.good > t.ok && t.ok > 0.0 && t.good <= 1.0));
    }

    #[test]
    fn groups_and_banner_in_metadata_mode() {
        let p = assess(
            &[m("tool_success", Some(0.95), 10), m("plan_adherence", None, 0), m("task_completion", None, 0),
              m("tool_call_validity", None, 0), m("prompt_clarity", Some(0.08), 27)],
            "metadata",
        );
        let g: Vec<_> = p.facts.iter().map(|f| (f.metric.as_str(), f.group)).collect();
        assert_eq!(g, vec![("tool_success", "measured"), ("plan_adherence", "needs_content"), ("task_completion", "needs_content"),
                           ("tool_call_validity", "not_recorded"), ("prompt_clarity", "measured")]);
        assert_eq!(p.facts[0].tone, Some("green"));
        assert_eq!(p.facts[0].bar_pct, Some(95));
        assert_eq!(p.facts[4].tone, Some("red"));
        let b = p.banner.unwrap();
        assert_eq!(b.to, "/settings/evaluation");
        assert!(b.reason.contains("metadata"));
        assert!(!p.nothing_measured);
    }

    #[test]
    fn content_mode_without_scores_is_not_recorded_and_has_no_banner() {
        let p = assess(&[m("plan_adherence", None, 0)], "content");
        assert_eq!(p.facts[0].group, "not_recorded");
        assert!(p.banner.is_none());
        assert!(p.nothing_measured);
    }

    #[test]
    fn a_value_without_observations_is_not_measured() {
        let p = assess(&[m("tool_success", Some(0.9), 0)], "metadata");
        assert_eq!(p.facts[0].group, "not_recorded");
        assert_eq!(p.facts[0].tone, None);
    }

    #[test]
    fn every_listed_metric_has_a_definition_and_a_threshold() {
        for i in INFO {
            assert!(!i.definition.is_empty() && !i.produced_by.is_empty(), "{}", i.metric);
            assert!(THRESHOLDS.iter().any(|t| t.metric == i.metric), "{}", i.metric);
        }
    }
}
