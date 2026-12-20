//! Plain-words descriptions of rules.
use crate::catalogue::{self, ValueType};
use crate::repeat::{self, Repeat, Step};
use crate::rule::{Action, Cond, Mode, Op, Over, Rule, Scope, Trigger};
use serde_json::Value;

/// Describes a rule in deterministic English.
pub fn describe(rule: &Rule) -> String {
    let mut s = format!("{}, if {}, {}.", head(rule), cond(&rule.when, false), join(rule.then.iter().map(action).collect(), "and"));
    if rule.cooldown_s > 0 {
        s.push_str(&format!(" At most once every {}{}.", duration(rule.cooldown_s), per(rule.scope)));
    }
    if rule.once {
        s.push_str(&format!(" Fires only once{}.", per(rule.scope)));
    }
    s.push_str(&repeat_words(rule));
    if rule.mode == Mode::Shadow {
        s.push_str(" Shadow mode: it only records what would happen.");
    }
    if !rule.enabled {
        s.push_str(" This rule is disabled.");
    }
    s
}

/// How often the rule warns again (empty for every request).
fn repeat_words(rule: &Rule) -> String {
    if !repeat::applies(rule) {
        return if rule.repeat.is_some_and(|r| r != Repeat::EveryRequest) {
            " Its repeat setting does not apply: a rule that blocks, stops, changes or throttles requests acts on every match.".into()
        } else {
            String::new()
        };
    }
    match repeat::effective(rule) {
        Repeat::EveryRequest => String::new(),
        Repeat::PerTurn => " It warns at most once per turn.".into(),
        Repeat::Crossing(step) => {
            let Some((m, Some(t))) = repeat::watched(&rule.when) else {
                return " It warns when the value first crosses its threshold and again at each next step, at most once per turn.".into();
            };
            let show = |x: f64| repeat::show(m, x);
            let again = match step {
                Step::Double if t <= 0.0 => return format!(" It warns once{}.", per(rule.scope)),
                Step::Double => format!("again at {}, {}, {} and so on (each doubling)", show(t * 2.0), show(t * 4.0), show(t * 8.0)),
                Step::Add(a) => format!("again at {}, {} and so on (every {})", show(t + a), show(t + 2.0 * a), show(a)),
            };
            format!(" It warns when it first reaches {}, {again}, once per level and at most once per turn.", show(t))
        }
    }
}

fn per(scope: Scope) -> &'static str {
    match scope {
        Scope::Session => " per session",
        Scope::Subagent => " per subagent",
        Scope::Day => " per day",
        Scope::Request | Scope::Global => "",
    }
}

fn plural(n: u32, unit: &str) -> String {
    if n == 1 {
        format!("1 {unit}")
    } else {
        format!("{n} {unit}s")
    }
}

#[allow(unknown_lints, clippy::manual_is_multiple_of)] // is_multiple_of is newer than the workspace MSRV
fn duration(s: u32) -> String {
    if s % 3600 == 0 {
        plural(s / 3600, "hour")
    } else if s % 60 == 0 {
        plural(s / 60, "minute")
    } else {
        plural(s, "second")
    }
}

fn head(rule: &Rule) -> String {
    let client = match rule.filters.client.as_slice() {
        [] => String::new(),
        names => format!("{} ", join(names.iter().map(|c| client_name(c)).collect(), "or")),
    };
    let mut h = match rule.on {
        Trigger::BeforeRequest => format!("Before each {client}request"),
        Trigger::AfterResponse => format!("After each {client}response"),
        Trigger::ToolCall => format!("On each {client}tool call"),
        Trigger::ToolResult => format!("On each {client}tool result"),
        Trigger::Tick => "Every 30 seconds".to_string(),
    };
    if !rule.filters.model.is_empty() {
        h.push_str(&format!(" for {}", join(rule.filters.model.clone(), "or")));
    }
    if !rule.filters.subagent_type.is_empty() {
        h.push_str(&format!(" by {} subagents", join(rule.filters.subagent_type.clone(), "or")));
    }
    h
}

fn client_name(c: &str) -> String {
    match c {
        "claude_code" => "Claude Code".to_string(),
        other => other.to_string(),
    }
}

/// "a", "a and b", "a, b and c".
fn join(items: Vec<String>, word: &str) -> String {
    match items.len() {
        0 => String::new(),
        1 => items[0].clone(),
        n => format!("{} {word} {}", items[..n - 1].join(", "), items[n - 1]),
    }
}

fn cond(c: &Cond, nested: bool) -> String {
    let wrap = |s: String| if nested { format!("({s})") } else { s };
    match c {
        Cond::All { all } => wrap(join(all.iter().map(|c| cond(c, true)).collect(), "and")),
        Cond::Any { any } => wrap(join(any.iter().map(|c| cond(c, true)).collect(), "or")),
        Cond::Not { not } => format!("it is not the case that {}", cond(not, true)),
        Cond::Leaf { metric, op, value, .. } => leaf(metric, *op, value),
    }
}

fn num(f: f64) -> String {
    if f.fract() == 0.0 && f.abs() < 1e15 {
        format!("{}", f as i64)
    } else {
        format!("{f}")
    }
}

fn money(f: f64) -> String {
    if f.fract() == 0.0 && f.abs() < 1e15 {
        format!("${}", f as i64)
    } else if ((f * 100.0).round() - f * 100.0).abs() < 1e-9 {
        format!("${f:.2}")
    } else {
        format!("${f}")
    }
}

/// (subject including its verb, suffix after the value, shown as money)
fn number_phrase(metric: &str) -> (String, &'static str, bool) {
    if let Some((scope, base)) = metric.split_once('.') {
        let s = match scope {
            "session" => Some("the session"),
            "subagent" => Some("the subagent"),
            "day" => Some("the day"),
            "global" => Some("all activity"),
            _ => None,
        };
        if let Some(s) = s {
            return match base {
                "cost_usd" => (format!("{s} has cost"), "", true),
                "turns" => (format!("{s} has had"), " turns", false),
                "requests" => (format!("{s} has made"), " requests", false),
                "subagents" => (format!("{s} has started"), " subagents", false),
                "cache_misses" => (format!("{s} has had"), " cache misses", false),
                "retries" => (format!("{s} has had"), " retries", false),
                "duration_s" => (format!("{s} has been running for"), " seconds", false),
                "idle_s" => (format!("{s} has been idle for"), " seconds", false),
                "requests_per_min" => (format!("{s} is making"), " requests per minute", false),
                "cost_per_hour_usd" => (format!("{s} is spending"), " per hour", true),
                _ => (format!("{s} {base} is"), "", false),
            };
        }
    }
    match metric {
        "request.input_tokens_est" => ("the estimated input size is".into(), " tokens", false),
        "request.est_cost_usd" => ("the estimated request cost is".into(), "", true),
        "request.max_tokens" => ("the max_tokens setting is".into(), "", false),
        "request.tools_count" => ("the number of tools in the request is".into(), "", false),
        "request.cache_loss_usd" => ("the predicted cache loss is".into(), "", true),
        "tool.loop_repeats" => ("the same tool call has been repeated".into(), " times", false),
        "tool.consecutive_errors" => ("the number of tool errors in a row is".into(), "", false),
        "tool.duration_s" => ("the tool took".into(), " seconds", false),
        other => (format!("{other} is"), "", false),
    }
}

fn string_subject(metric: &str) -> String {
    match metric {
        "request.model" => "the model".into(),
        "request.client" => "the client".into(),
        "request.cache_loss_cause" => "the cache-loss cause".into(),
        "tool.name" => "the tool name".into(),
        other => other.to_string(),
    }
}

/// (phrase when true, phrase when false)
fn bool_phrase(metric: &str) -> (String, String) {
    match metric {
        "request.is_subagent" => ("the request is from a subagent".into(), "the request is not from a subagent".into()),
        "request.cache_hit_predicted" => ("a cache hit is predicted".into(), "a cache hit is not predicted".into()),
        "request.stopped" => ("the run was stopped from the dashboard".into(), "the run was not stopped from the dashboard".into()),
        other => (other.to_string(), format!("not {other}")),
    }
}

fn leaf(metric: &str, op: Op, value: &Value) -> String {
    let ty = catalogue::metric(metric).map(|m| m.ty);
    if value.is_null() && metric == crate::builtin::QUOTA_RPM_METRIC {
        return "the workspace's requests this minute (all replicas) reach its requests-per-minute quota (set per workspace)".into();
    }
    if value.is_null() && metric == crate::builtin::QUOTA_STREAMS_METRIC {
        return "the workspace's open streaming requests (all replicas) reach its concurrent-streams quota (set per workspace)".into();
    }
    match ty {
        Some(ValueType::Bool) => {
            let want = value.as_bool().unwrap_or(true) == (op == Op::Eq);
            let (t, f) = bool_phrase(metric);
            if want { t } else { f }
        }
        Some(ValueType::Number) if value.is_null() => {
            let (subject, _, _) = number_phrase(metric);
            format!("{subject} a level that is not set (never)")
        }
        Some(ValueType::Number) => {
            let (subject, suffix, is_money) = number_phrase(metric);
            let fmt = |v: &Value| match v.as_f64() {
                Some(f) if is_money => money(f),
                Some(f) => num(f),
                None => v.to_string(),
            };
            let (phrase, rhs) = match op {
                Op::In => ("one of", join(value.as_array().map(|a| a.iter().map(fmt).collect()).unwrap_or_default(), "or")),
                _ => (
                    match op {
                        Op::Gt => "more than",
                        Op::Ge => "at least",
                        Op::Lt => "less than",
                        Op::Le => "at most",
                        Op::Eq => "exactly",
                        _ => "other than",
                    },
                    fmt(value),
                ),
            };
            format!("{subject} {phrase} {rhs}{suffix}")
        }
        Some(ValueType::String) | None => {
            let subject = string_subject(metric);
            let text = |v: &Value| v.as_str().map(str::to_string).unwrap_or_else(|| v.to_string());
            match op {
                Op::Eq => format!("{subject} is {}", text(value)),
                Op::Ne => format!("{subject} is not {}", text(value)),
                Op::In => format!(
                    "{subject} is one of {}",
                    join(value.as_array().map(|a| a.iter().map(text).collect()).unwrap_or_default(), "or")
                ),
                Op::StartsWith => format!("{subject} starts with {}", text(value)),
                Op::Contains => format!("{subject} contains {}", text(value)),
                Op::Matches => format!("{subject} matches the pattern {}", text(value)),
                other => format!("{subject} {} {}", other.as_str(), text(value)),
            }
        }
    }
}

fn over(o: Over) -> &'static str {
    match o {
        Over::Warn => "warn",
        Over::Block => "block",
    }
}

fn quoted(s: &str) -> String {
    format!("\"{s}\"")
}

fn action(a: &Action) -> String {
    match a {
        Action::Warn { message: None } => "warn".into(),
        Action::Warn { message: Some(m) } => format!("warn ({})", quoted(m)),
        Action::Block { message: None } => "block the request".into(),
        Action::Block { message: Some(m) } => format!("block the request ({})", quoted(m)),
        Action::StopSession { .. } => "stop the session".into(),
        Action::SwitchModel { to } => format!("switch to {to}"),
        Action::CapMaxTokens { max } => format!("cap max_tokens at {max}"),
        Action::SetEffort { effort } => format!("set effort to {effort}"),
        Action::DisableThinking {} => "turn thinking off".into(),
        Action::CompressMore { level } => format!("compress harder (level {level})"),
        Action::AddNote { text } => format!("add the note {} to the last message", quoted(text)),
        Action::Notify { channel, .. } => format!("notify {channel}"),
        Action::Delay { seconds } => format!("wait {}", plural(*seconds, "second")),
        Action::RateLimit { per_min, max_wait_s, over: o } => format!(
            "limit requests to {per_min} per minute (waiting up to {}, then {})",
            plural(*max_wait_s, "second"),
            over(*o)
        ),
        Action::MaxConcurrentSubagents { n, max_wait_s, over: o } => format!(
            "allow at most {n} subagent requests at once (waiting up to {}, then {})",
            plural(*max_wait_s, "second"),
            over(*o)
        ),
        Action::Tag { label } => format!("tag the run {}", quoted(label)),
        Action::AdvisorNote { .. } => "leave an advisor note".into(),
        Action::Audit {} => "write an audit record".into(),
        Action::Redact {} => "redact the matched text".into(),
    }
}
