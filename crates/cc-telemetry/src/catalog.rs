//! The field catalog: every value AgentQila may send outside Postgres, with its signal, kind (the value
//! validator), export class and the lowest level at which it is sent. A field that is not listed never leaves.
//! No kind accepts free text.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

/// Bumped whenever a field, metric, event or enum changes (the data sheet shows it).
pub const CATALOG_VERSION: u32 = 3;

/// Where a field travels.
pub type Signal = &'static str;
/// The value validator of a field.
pub type Kind = &'static str;
/// public | pseudonymized | restricted | local_only. `restricted` is dropped like `local_only` unless an export rule
/// names the field.
pub type Class = &'static str;
/// error | warn | info | debug.
pub type Level = &'static str;

/// Every signal.
pub const SIGNALS: [Signal; 5] = ["span", "event", "metric_attr", "log_attr", "resource"];
/// Every kind.
pub const KINDS: [Kind; 13] = [
    "enum", "enum_list", "int", "float", "bool", "pseudonym", "model_name", "slug", "version", "identifier", "tool", "guard_rule",
    "field_name",
];
/// Every export class.
pub const CLASSES: [Class; 4] = ["public", "pseudonymized", "restricted", "local_only"];
/// Every level, least to most verbose.
pub const LEVELS: [Level; 4] = ["error", "warn", "info", "debug"];
/// (level, logs, traces) for the data sheet; metrics are sent at every level.
pub const LEVEL_TABLE: [(Level, &str, &str); 4] = [
    ("error", "component and export failures", "none"),
    (
        "warn",
        "+ guard rule firings, secret block/warn, tool refusals, denials, interruptions and failures",
        "spans only for requests with a warn, block or error",
    ),
    ("info", "+ one summary record per request (cc.turn.summary)", "one span per request (no step events)"),
    ("debug", "+ approved tool calls", "+ cc.preprocess and upstream child spans and one cc.step event per component"),
];

/// Client ids (cc-policy). `runtime` is the in-process guard's client id: listed so a later in-app exporter can
/// use it; v1 exports from the proxy only.
pub const CLIENTS: [&str; 6] = ["claude_code", "codex", "cursor", "sdk", "unknown", "runtime"];
/// Upstream providers.
pub const PROVIDERS: [&str; 3] = ["anthropic", "openai", "generic"];
/// Observe-only components: they record what happened (a user refusing a tool is `warned` on the
/// `tool_decisions` step) but never change a request, so the request outcome ignores them.
pub const OBSERVE_COMPONENTS: [&str; 2] = ["tool_decisions", "debug_hold"];
/// Request outcomes.
pub const REQUEST_OUTCOMES: [&str; 4] = ["ok", "warned", "blocked", "error"];
/// Tool decision outcomes.
pub const TOOL_OUTCOMES: [&str; 6] = ["approved", "failed", "rejected_user", "denied_rule", "denied_hook", "interrupted"];
/// Why a response ended (the GenAI semantic-convention vocabulary, mapped by the host from the provider's own words).
pub const FINISH_REASONS: [&str; 6] = ["stop", "length", "tool_calls", "content_filter", "error", "other"];
/// GenAI operation names on spans.
pub const OPERATIONS: [&str; 2] = ["chat", "execute_tool"];
/// GenAI tool types: a built-in tool is a `function`, an MCP server's tool an `extension`.
pub const TOOL_TYPES: [&str; 2] = ["function", "extension"];
/// Token types.
pub const TOKEN_TYPES: [&str; 4] = ["input", "output", "cache_read", "cache_write"];
/// Why the guard dropped a field.
pub const DROP_REASONS: [&str; 7] = ["uncatalogued", "local_only", "kind", "no_key", "panic", "rule", "seal"];
/// `cc.field` of a `panic` drop: the whole batch of records a builder was making when it panicked (the host gets
/// empty records and this count instead of an error).
pub const RECORDS_FIELD: &str = "records";
/// Guard rule modes.
pub const GUARD_MODES: [&str; 2] = ["enforce", "shadow"];
/// Firing outcomes that are exported. `applied` (a deferred block taking effect) is never exported: the firing was
/// already exported as `done` when it fired.
pub const GUARD_OUTCOMES: [&str; 3] = ["done", "shadow", "overridden"];
/// Action outcomes, normalised: `skipped: <why>` -> skipped, `wait <n> ms` -> wait, `over: warn` -> over_warn.
pub const ACTION_OUTCOMES: [&str; 9] =
    ["done", "shadow", "overridden", "skipped", "wait", "queued", "over_warn", "over_block", "other"];

/// Built-in tool names (Claude Code, Codex); anything else is exported as mcp:<server>, mcp:other or other.
pub const BUILTIN_TOOLS: [&str; 24] = [
    "Agent", "Bash", "BashOutput", "Edit", "ExitPlanMode", "Glob", "Grep", "KillShell", "LS", "MultiEdit",
    "NotebookEdit", "NotebookRead", "Read", "SlashCommand", "Skill", "Task", "TodoWrite", "WebFetch", "WebSearch",
    "Write", "apply_patch", "local_shell", "shell", "update_plan",
];
/// First tokens of a Bash command exported as its command class; anything else is `other`.
pub const COMMAND_VOCAB: [&str; 58] = [
    "git", "npm", "pnpm", "yarn", "pip", "python", "pytest", "cargo", "go", "node", "ls", "cat", "grep", "find", "rm",
    "mv", "cp", "mkdir", "curl", "docker", "kubectl", "make", "gh", "npx", "uv", "bash", "sh", "powershell", "rg",
    "sed", "awk", "head", "tail", "wc", "echo", "cd", "touch", "chmod", "tar", "wget", "ssh", "scp", "psql",
    "terraform", "dotnet", "java", "mvn", "gradle", "tsc", "jest", "ruff", "black", "mypy", "maturin", "rustc",
    "rustup", "wasm-pack", "node-gyp",
];
/// `git` subcommands exported as `git <sub>`; any other is `git other`.
pub const GIT_SUBCOMMANDS: [&str; 26] = [
    "status", "diff", "log", "show", "add", "commit", "push", "pull", "fetch", "checkout", "switch", "branch", "merge",
    "rebase", "reset", "restore", "stash", "clean", "tag", "remote", "clone", "init", "worktree", "rev-parse", "blame",
    "cherry-pick",
];

/// What never leaves the machine through the OpenTelemetry export, at any level (the data sheet lists these
/// verbatim). The two items a user-configured `notify` channel also carries say so.
pub const NEVER_LEAVES: [&str; 10] = [
    "User and account ids, e-mail addresses and user names.",
    "Host names and machine identifiers.",
    "File paths, repository and project names, working directories.",
    "Command lines and tool arguments: a Bash command leaves only as its command class (for example `git status`).",
    "Prompts, responses, tool input and tool output.",
    "Decision text and detail of CC components; guard rule names, messages, notes and matched metric values \
     (a `notify` rule you configure sends its own name, message and values to your channel: see Notification channels).",
    "Agent ids, session ids and tool_use ids (run, request and conversation ids leave only as pseudonyms; a `notify` \
     webhook you configure carries the raw session id: see Notification channels).",
    "Names of custom guard rules (sent as `custom`), raw MCP tool names (sent as `mcp:<server>`) and model names \
     that are not in the price table (sent as `other`) (a `notify` rule you configure sends its own name to your \
     channel: see Notification channels).",
    "Run tags and the labels of the guard's `tag` action, and the text of `audit` and `advisor_note` actions.",
    "API keys, auth headers, the `otel.headers` value, webhook URLs and the pseudonym key.",
];

/// The other way data can leave: notification channels the user configures for guard rules (Plan B, `notify`).
/// Not governed by this catalog; the data sheet states it so a reviewer sees both channels.
pub const NOTIFY_CHANNEL: [&str; 4] = [
    "Guard rules with a `notify` action send a message to a channel you configure (`rule_channels`: Slack, Teams or \
     generic JSON webhooks, desktop toasts, the status line). Nothing is sent unless you add such a rule and channel.",
    "A webhook message carries: the rule's name and id, the raw session (root run) id, the rule's message text \
     (secrets redacted), cost in USD, turns, the matched metric values, the time it fired (`at`, epoch seconds) \
     and the run's dashboard URL (crates/cc-rules/src/notify.rs).",
    "These messages go to the URL you configured, not through the OpenTelemetry export: this catalog, its levels and \
     its pseudonyms do not apply to them.",
    "Turning telemetry export on or off does not change notifications; remove the rule's `notify` action or the \
     channel to stop them.",
];

/// What an application running the embedded SDK uploads to its own AgentQila control plane (shared mode): a third
/// way data leaves a process, apart from the OpenTelemetry export and the notification channels. `cc-embed::ingest` is
/// the allow-list (the host builds only these fields; the server checks them again).
pub const EMBEDDED_UPLOAD: [&str; 6] = [
    "An application that embeds the SDK (`Runtime`, shared mode only) uploads content-free records to the AgentQila dashboard it was configured with (`CC_URL`), over HTTPS, in batches (`POST /api/runtime/records`). They are stored in that install's own database. They do not go through the OpenTelemetry export: this catalog, its levels and its pseudonyms do not apply to them.",
    "A record is one of: run begin and end (run id, parent run id, project id, conversation id, client label, outcome, request count); usage (request id, model name, input, output and cache token counts, lease id, partial flag; the server prices it, a host never sends a cost); a decision summary (the canonical decision JSON: which checks ran and what each decided, with the principal, workspace and project ids); a step (component, action, duration, token counts before and after); a tool decision (tool key, outcome, reason, direction - model request, reply, stream or tool execute -, asset id); a guard, budget or moderation event (action, rule id, category, severity, count); and per-minute outcome counts.",
    "Every record is bound by the server to the credential that uploaded it (org, workspace, principal, delegation chain); a record naming another is refused. A value that is not an id, a code, a number or a model name in shape (long, multi-line) is refused.",
    "Never uploaded: prompts, replies, tool inputs and outputs, PII vault values, system prompts, headers, tokens, provider keys, cost figures.",
    "Uploaded batches are gzip, at most 1 MiB, retried with an idempotency key; usage is never dropped, telemetry is bounded and counted when dropped. Hosts are listed (process id, language, SDK version, counts) in Account > Workspaces > Runtime.",
    "There is no setting to turn the upload off: without it the control plane cannot charge the spend. An organization that does not want it leaves the workspace `proxy_only` (the default).",
];

/// One exportable (or explicitly never exported) field.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Field {
    /// Attribute name.
    pub name: &'static str,
    /// Signal it travels on.
    pub signal: Signal,
    /// Value validator.
    pub kind: Kind,
    /// Export class.
    pub export_class: Class,
    /// Lowest level at which it is sent.
    pub level: Level,
    /// What it is.
    pub description: &'static str,
    /// Allowed values of an `enum`.
    pub values: Vec<String>,
}

/// One metric instrument.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Metric {
    /// Metric name.
    pub name: &'static str,
    /// counter | histogram.
    pub instrument: &'static str,
    /// UCUM unit.
    pub unit: &'static str,
    /// Attribute names (each a catalogued `metric_attr`).
    pub attrs: Vec<&'static str>,
    /// What it measures.
    pub description: &'static str,
}

/// One log event.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct LogEvent {
    /// `event.name`.
    pub name: &'static str,
    /// Lowest level at which it is sent.
    pub level: Level,
    /// What it reports.
    pub description: &'static str,
}

/// Closed lists the host owns (Python `context_compiler.trace`): component ids and step actions.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct Facts {
    /// Trace component ids (`trace.COMPONENT_IDS`).
    pub components: Vec<String>,
    /// Step actions (`trace.ACTIONS`).
    pub actions: Vec<String>,
}

/// The log events.
pub fn log_events() -> Vec<LogEvent> {
    vec![
        LogEvent {
            name: "cc.component.error",
            level: "error",
            description: "A CC component failed on a request (exception type only); the request continued unchanged.",
        },
        LogEvent {
            name: "cc.guard.fired",
            level: "warn",
            description: "One guard rule firing on any trigger (built-in id or custom; trigger, mode, outcome, first \
                          action). Shadow firings included; a deferred block taking effect is not exported again.",
        },
        LogEvent { name: "cc.secret.blocked", level: "warn", description: "Secret-looking content was blocked (item count only)." },
        LogEvent {
            name: "cc.secret.warned",
            level: "warn",
            description: "Secret-looking content was sent upstream in warn mode (item count only).",
        },
        LogEvent {
            name: "cc.tool.decision",
            level: "warn",
            description: "A tool call was refused, denied, interrupted or failed; approved calls are sent from debug.",
        },
        LogEvent {
            name: "cc.turn.summary",
            level: "info",
            description: "One record per request with usage (tokens, cost, savings, outcome); sum by run and turn.",
        },
    ]
}

fn strs<S: AsRef<str>>(v: &[S]) -> Vec<String> {
    v.iter().map(|s| s.as_ref().to_string()).collect()
}

/// All command classes (`COMMAND_VOCAB` without git, `git <sub>`, `git other`, `other`).
pub fn command_classes() -> Vec<String> {
    let mut v: Vec<String> = COMMAND_VOCAB.iter().filter(|c| **c != "git").map(|c| c.to_string()).collect();
    v.extend(GIT_SUBCOMMANDS.iter().map(|s| format!("git {s}")));
    v.push("git other".into());
    v.push("other".into());
    v
}

/// The catalog for one host's facts.
#[derive(Debug, Clone)]
pub struct Catalog {
    /// Every field.
    pub fields: Vec<Field>,
    /// Every metric.
    pub metrics: Vec<Metric>,
    /// Every log event.
    pub events: Vec<LogEvent>,
    index: HashMap<(String, String), usize>,
    names: HashSet<String>,
}

impl Catalog {
    /// Builds the catalog. `facts` supplies the trace component and action enums.
    pub fn new(facts: &Facts) -> Catalog {
        let events = log_events();
        let event_names: Vec<String> = events.iter().map(|e| e.name.to_string()).collect();
        let comps = facts.components.clone();
        let acts = facts.actions.clone();
        let classes = command_classes();
        let triggers = strs(&cc_rules::rule::Trigger::ALL.map(|t| t.as_str()));
        let rule_actions = strs(&cc_rules::rule::ACTION_NAMES);
        let f = |name, signal, kind, export_class, level, description, values: Vec<String>| Field {
            name,
            signal,
            kind,
            export_class,
            level,
            description,
            values,
        };
        let e = Vec::new;
        let fields = vec![
            // resource
            f("service.name", "resource", "slug", "public", "error", "otel.service_name from your own config (default context-compiler).", e()),
            f("service.version", "resource", "version", "public", "error", "AgentQila version.", e()),
            f("deployment.environment", "resource", "slug", "public", "error", "otel.environment from your own config, when set (e.g. dev, prod).", e()),
            f("host.name", "resource", "slug", "restricted", "debug", "Host name: never exported.", e()),
            // span: the request's root span
            f("gen_ai.operation.name", "span", "enum", "public", "warn", "chat for the request span, execute_tool for a tool call span.", strs(&OPERATIONS)),
            f("gen_ai.provider.name", "span", "enum", "public", "warn", "Upstream provider.", strs(&PROVIDERS)),
            f("gen_ai.request.model", "span", "model_name", "public", "warn", "Requested model.", e()),
            f("gen_ai.usage.input_tokens", "span", "int", "public", "warn", "Uncached input tokens the provider billed.", e()),
            f("gen_ai.usage.output_tokens", "span", "int", "public", "warn", "Output tokens.", e()),
            f("gen_ai.response.model", "span", "model_name", "public", "warn", "Model that answered, when the provider reported it.", e()),
            f("gen_ai.response.finish_reasons", "span", "enum_list", "public", "warn", "Why the response ended, when the provider reported it.", strs(&FINISH_REASONS)),
            f("gen_ai.usage.cache_read.input_tokens", "span", "int", "public", "warn", "Input tokens served from the prompt cache (standard name; cc.usage.cache_read_tokens is the same number).", e()),
            f("gen_ai.usage.cache_creation.input_tokens", "span", "int", "public", "warn", "Input tokens written to the prompt cache (standard name; cc.usage.cache_write_tokens is the same number).", e()),
            f("gen_ai.tool.name", "span", "tool", "public", "info", "Tool of a tool call span, bounded (built-in, mcp:<server>, other).", e()),
            f("gen_ai.tool.type", "span", "enum", "public", "info", "function for a built-in tool, extension for an MCP tool.", strs(&TOOL_TYPES)),
            f("cc.tool.outcome", "span", "enum", "public", "info", "Tool decision outcome of a tool call span.", strs(&TOOL_OUTCOMES)),
            f("cc.usage.cache_read_tokens", "span", "int", "public", "warn", "Prompt-cache read tokens.", e()),
            f("cc.usage.cache_write_tokens", "span", "int", "public", "warn", "Prompt-cache write tokens.", e()),
            f("gen_ai.conversation.id", "span", "pseudonym", "pseudonymized", "warn", "Conversation key, as a pseudonym.", e()),
            f("cc.run.id", "span", "pseudonym", "pseudonymized", "warn", "Run (session or subagent) id, as a pseudonym.", e()),
            f("cc.request.id", "span", "pseudonym", "pseudonymized", "warn", "Request id, as a pseudonym.", e()),
            f("cc.client", "span", "enum", "public", "warn", "Client that sent the request.", strs(&CLIENTS)),
            f("cc.outcome", "span", "enum", "public", "warn", "Request outcome.", strs(&REQUEST_OUTCOMES)),
            f("cc.cost.usd", "span", "float", "public", "warn", "Request cost in USD from the provider's usage.", e()),
            f("cc.compression.tokens_saved", "span", "int", "public", "warn", "Tokens CC removed from the request.", e()),
            f("cc.proxy.overhead_ms", "span", "float", "public", "warn", "Arrival at the proxy to sent upstream, ms.", e()),
            f("http.response.status_code", "span", "int", "public", "warn", "Upstream HTTP status.", e()),
            f("cc.streamed", "span", "bool", "public", "warn", "The response was streamed.", e()),
            f("cc.agent.id", "span", "slug", "local_only", "debug", "Agent id: never exported.", e()),
            f("enduser.id", "span", "slug", "restricted", "debug", "User or account id: never exported.", e()),
            f("user.email", "span", "slug", "restricted", "debug", "E-mail address: never exported.", e()),
            f("gen_ai.prompt", "span", "slug", "local_only", "debug", "Prompt text: never exported.", e()),
            f("gen_ai.completion", "span", "slug", "local_only", "debug", "Response text: never exported.", e()),
            // event: cc.step, one per component (debug)
            f("cc.component", "event", "enum", "public", "debug", "CC component.", comps.clone()),
            f("cc.action", "event", "enum", "public", "debug", "What the component did.", acts.clone()),
            f("cc.tokens_before", "event", "int", "public", "debug", "Tokens before the component.", e()),
            f("cc.tokens_after", "event", "int", "public", "debug", "Tokens after the component.", e()),
            f("cc.duration_ms", "event", "float", "public", "debug", "Time the component took, ms.", e()),
            f("cc.decision", "event", "slug", "local_only", "debug", "The component's decision text: never exported.", e()),
            f("cc.detail", "event", "slug", "local_only", "debug", "The component's detail JSON: never exported.", e()),
            // metric attributes (metrics are sent at every level)
            f("cc.client", "metric_attr", "enum", "public", "error", "Client.", strs(&CLIENTS)),
            f("gen_ai.provider.name", "metric_attr", "enum", "public", "error", "Upstream provider.", strs(&PROVIDERS)),
            f("gen_ai.request.model", "metric_attr", "model_name", "public", "error", "Requested model.", e()),
            f("gen_ai.operation.name", "metric_attr", "enum", "public", "error", "Always chat.", strs(&["chat"])),
            f("gen_ai.token.type", "metric_attr", "enum", "public", "error", "Token type.", strs(&TOKEN_TYPES)),
            f("cc.outcome", "metric_attr", "enum", "public", "error", "Request outcome.", strs(&REQUEST_OUTCOMES)),
            f("cc.component", "metric_attr", "enum", "public", "error", "CC component.", comps.clone()),
            f("cc.action", "metric_attr", "enum", "public", "error", "What the component did.", acts.clone()),
            f("cc.tool", "metric_attr", "tool", "public", "error", "Tool, bounded (built-in, mcp:<server>, other).", e()),
            f("cc.command_class", "metric_attr", "enum", "public", "error", "Bash command class.", classes.clone()),
            f("cc.tool.outcome", "metric_attr", "enum", "public", "error", "Tool decision outcome.", strs(&TOOL_OUTCOMES)),
            f("cc.guard.rule", "metric_attr", "guard_rule", "public", "error", "Built-in guard rule id, or custom.", e()),
            f("cc.guard.trigger", "metric_attr", "enum", "public", "error", "Event the rule ran on.", triggers.clone()),
            f("cc.guard.mode", "metric_attr", "enum", "public", "error", "enforce or shadow.", strs(&GUARD_MODES)),
            f("cc.guard.outcome", "metric_attr", "enum", "public", "error", "Firing outcome.", strs(&GUARD_OUTCOMES)),
            f("cc.guard.action", "metric_attr", "enum", "public", "error", "Rule action.", rule_actions.clone()),
            f("cc.guard.action_outcome", "metric_attr", "enum", "public", "error", "What happened to the action.", strs(&ACTION_OUTCOMES)),
            f("cc.signal", "metric_attr", "enum", "public", "error", "Signal of a dropped field.", strs(&SIGNALS)),
            f("cc.field", "metric_attr", "field_name", "public", "error", "Dropped field (catalogued name, uncatalogued, or records for a lost batch).", e()),
            f("cc.reason", "metric_attr", "enum", "public", "error", "Why the field was dropped.", strs(&DROP_REASONS)),
            // log attributes
            f("event.name", "log_attr", "enum", "public", "error", "Log event name.", event_names),
            f("cc.run.id", "log_attr", "pseudonym", "pseudonymized", "error", "Run id, as a pseudonym.", e()),
            f("cc.request.id", "log_attr", "pseudonym", "pseudonymized", "error", "Request id, as a pseudonym.", e()),
            f("gen_ai.conversation.id", "log_attr", "pseudonym", "pseudonymized", "error", "Conversation key, as a pseudonym.", e()),
            f("cc.component", "log_attr", "enum", "public", "error", "CC component.", comps),
            f("error.type", "log_attr", "identifier", "public", "error", "Exception type name (never its message).", e()),
            f("cc.action", "log_attr", "enum", "public", "warn", "What the component did.", acts),
            f("cc.guard.rule", "log_attr", "guard_rule", "public", "warn", "Built-in guard rule id, or custom.", e()),
            f("cc.guard.trigger", "log_attr", "enum", "public", "warn", "Event the rule ran on.", triggers),
            f("cc.guard.mode", "log_attr", "enum", "public", "warn", "enforce or shadow.", strs(&GUARD_MODES)),
            f("cc.guard.outcome", "log_attr", "enum", "public", "warn", "Firing outcome.", strs(&GUARD_OUTCOMES)),
            f("cc.guard.action", "log_attr", "enum", "public", "warn", "The firing's first action.", rule_actions),
            f("cc.guard.actions", "log_attr", "int", "public", "warn", "How many actions the firing carried.", e()),
            f("cc.secret.items", "log_attr", "int", "public", "warn", "How many pieces held secret-looking content.", e()),
            f("cc.tool", "log_attr", "tool", "public", "warn", "Tool, bounded (built-in, mcp:<server>, other).", e()),
            f("cc.command_class", "log_attr", "enum", "public", "warn", "Bash command class.", classes),
            f("cc.tool.outcome", "log_attr", "enum", "public", "warn", "Tool decision outcome.", strs(&TOOL_OUTCOMES)),
            f("cc.tool.interrupted", "log_attr", "bool", "public", "warn", "The user interrupted the turn.", e()),
            f("cc.tool.gap_ms", "log_attr", "int", "public", "warn", "Previous response end to this request, ms (approval + tool run + client time).", e()),
            f("cc.client", "log_attr", "enum", "public", "warn", "Client.", strs(&CLIENTS)),
            f("cc.client.version", "log_attr", "version", "public", "warn", "Client version, from the client's own User-Agent header.", e()),
            f("cc.turn.seq", "log_attr", "int", "public", "info", "Turn number within the run.", e()),
            f("gen_ai.request.model", "log_attr", "model_name", "public", "info", "Requested model.", e()),
            f("gen_ai.usage.input_tokens", "log_attr", "int", "public", "info", "Uncached input tokens.", e()),
            f("gen_ai.usage.output_tokens", "log_attr", "int", "public", "info", "Output tokens.", e()),
            f("cc.cost.usd", "log_attr", "float", "public", "info", "Request cost in USD.", e()),
            f("cc.compression.tokens_saved", "log_attr", "int", "public", "info", "Tokens CC removed.", e()),
            f("cc.outcome", "log_attr", "enum", "public", "info", "Request outcome.", strs(&REQUEST_OUTCOMES)),
            f("cc.tool.name", "log_attr", "slug", "local_only", "debug", "Raw tool name (MCP names can name private servers): never exported; cc.tool is sent instead.", e()),
            f("cc.tool.use_id", "log_attr", "slug", "local_only", "debug", "tool_use id: never exported.", e()),
            f("process.command_args", "log_attr", "slug", "local_only", "debug", "Command line and tool arguments: never exported; cc.command_class is sent instead.", e()),
            f("file.path", "log_attr", "slug", "local_only", "debug", "File paths: never exported.", e()),
            f("cc.guard.rule_name", "log_attr", "slug", "local_only", "debug", "A guard rule's name (user text): never exported.", e()),
            f("cc.guard.message", "log_attr", "slug", "local_only", "debug", "A guard rule's warn/block message: never exported.", e()),
            f("cc.guard.matched", "log_attr", "slug", "local_only", "debug", "The metric values a firing matched: never exported.", e()),
            f("cc.run.tags", "log_attr", "slug", "local_only", "debug", "Run tags and `tag` action labels (user text): never exported.", e()),
            f("cc.guard.note", "log_attr", "slug", "local_only", "debug", "Text of `audit` and `advisor_note` actions: never exported.", e()),
        ];
        let common = ["cc.client", "gen_ai.provider.name", "gen_ai.request.model"];
        let with = |extra: &[&'static str]| -> Vec<&'static str> { common.iter().copied().chain(extra.iter().copied()).collect() };
        let metrics = vec![
            Metric { name: "gen_ai.client.token.usage", instrument: "histogram", unit: "{token}", attrs: with(&["gen_ai.operation.name", "gen_ai.token.type"]), description: "Tokens per request by type (input, output, cache_read, cache_write)." },
            Metric { name: "gen_ai.client.operation.duration", instrument: "histogram", unit: "s", attrs: with(&["gen_ai.operation.name"]), description: "Request duration at the proxy, arrival to response finished." },
            Metric { name: "cc.requests", instrument: "counter", unit: "{request}", attrs: with(&["cc.outcome"]), description: "Proxied requests by outcome." },
            Metric { name: "cc.cost.usd", instrument: "counter", unit: "{USD}", attrs: with(&[]), description: "Spend in USD from provider usage." },
            Metric { name: "cc.compression.tokens_saved", instrument: "counter", unit: "{token}", attrs: with(&[]), description: "Tokens CC removed (whole request; not split by component)." },
            Metric { name: "cc.proxy.overhead", instrument: "histogram", unit: "ms", attrs: with(&[]), description: "Arrival at the proxy to sent upstream." },
            Metric { name: "cc.component.actions", instrument: "counter", unit: "{step}", attrs: with(&["cc.component", "cc.action"]), description: "Component steps by action." },
            Metric { name: "cc.tool.decisions", instrument: "counter", unit: "{call}", attrs: with(&["cc.tool", "cc.command_class", "cc.tool.outcome"]), description: "Tool calls by outcome." },
            Metric { name: "cc.tool.decision_gap", instrument: "histogram", unit: "ms", attrs: with(&["cc.tool.outcome"]), description: "Previous response end to the request carrying tool results (approval + tool run + client time); one value per request, labelled with its most significant outcome." },
            Metric { name: "cc.guard.firings", instrument: "counter", unit: "{firing}", attrs: vec!["cc.guard.rule", "cc.guard.trigger", "cc.guard.mode", "cc.guard.outcome", "cc.guard.action"], description: "Guard rule firings on every trigger, one per firing (action = the firing's first action); a deferred block taking effect is not counted again." },
            Metric { name: "cc.guard.actions", instrument: "counter", unit: "{action}", attrs: vec!["cc.guard.rule", "cc.guard.action", "cc.guard.action_outcome"], description: "Each action of each exported firing, with what happened to it." },
            Metric { name: "cc.otel.dropped", instrument: "counter", unit: "{field}", attrs: vec!["cc.signal", "cc.field", "cc.reason"], description: "Fields the export guard dropped." },
        ];
        let index = fields.iter().enumerate().map(|(i, f)| ((f.signal.to_string(), f.name.to_string()), i)).collect();
        let names = fields.iter().map(|f| f.name.to_string()).collect();
        Catalog { fields, metrics, events, index, names }
    }

    /// The field `name` on `signal`.
    pub fn field(&self, signal: &str, name: &str) -> Option<&Field> {
        self.index.get(&(signal.to_string(), name.to_string())).map(|i| &self.fields[*i])
    }

    /// True for a catalogued field name (any signal).
    pub fn is_field_name(&self, name: &str) -> bool {
        self.names.contains(name)
    }

    /// Span names that can be exported.
    pub fn span_names() -> [&'static str; 5] {
        ["chat {gen_ai.request.model}", "chat", "execute_tool {gen_ai.tool.name}", "cc.preprocess", "upstream"]
    }

    /// The whole catalog as JSON (the data sheet's `--format json`, and what bindings expose).
    pub fn to_json(&self) -> Value {
        json!({
            "catalog_version": CATALOG_VERSION,
            "levels": LEVELS,
            "fields": self.fields,
            "metrics": self.metrics,
            "events": self.events,
            "span_names": Catalog::span_names(),
            "span_event_names": ["cc.step"],
            "never_leaves": NEVER_LEAVES,
            "notification_channels": NOTIFY_CHANNEL,
            "scope": SCOPE,
        })
    }
}

/// What the catalog covers, stated on the data sheet.
pub const SCOPE: &str = "This sheet governs the OpenTelemetry (OTLP) export of the AgentQila proxy. v1 \
    exports from the proxy only: in-app guards (ContextInterceptor(rules=...) / RuntimeGuard, cc_wrap, the Node \
    RuleHost) export nothing through it. The one exception is the deprecated in-process CC_OTEL_ENDPOINT path: \
    any ContextInterceptor with it set exports request metrics (client `sdk`) through this same guard.";
