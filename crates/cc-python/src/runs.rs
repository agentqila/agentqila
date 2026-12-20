//! Python binding for the run tracker (cc-runs).
//!
//! The binding walks Python objects directly (no JSON round trip on the request path) and hands the Rust
//! tracker a normalised [`RequestView`]. Documented divergences from `json.dumps` / Python semantics, all for
//! inputs a real request does not contain:
//!
//! - text with lone surrogates is converted lossily (each becomes U+FFFD);
//! - in the conversation key, ints outside the i64/u64 range become floats, non-finite floats and objects
//!   JSON cannot hold become their `str()`, and dict keys that are none of str/bool/None/int/float become
//!   their `str()` (Python's `json.dumps` raises for them); keys that collide after coercion collapse.
//!
//! Tool-use rule (the same as `cc_runs::view::ToolUse::from_block`): `type == "tool_use"`, a string `id`;
//! `name` and `input.prompt|description|subagent_type` only when strings.

use cc_runs::ids::{self, canonical_uuid};
use cc_runs::redact::redact_secrets;
use cc_runs::text::{self, strip_reminders};
use cc_runs::tracker::{RunContext, RunIdentity, TurnSeed};
use cc_runs::view::{MessageView, RequestView, Role, ToolUse, SESSION_HEADER};
use pyo3::intern;
use pyo3::prelude::*;
use crate::ToPyAny;
use pyo3::types::{
    IntoPyDict, PyBool, PyByteArray, PyBytes, PyDict, PyFloat, PyList, PyInt, PyString, PyTuple,
};
use serde_json::{Map, Number, Value};

/// Nesting depth after which a value is converted by `str()` instead of recursing.
const MAX_DEPTH: usize = 100;

fn dget<'py>(d: &Bound<'py, PyDict>, key: &Bound<'py, PyString>) -> Option<Bound<'py, PyAny>> {
    d.get_item(key).ok().flatten()
}

/// A Python str as a Rust String; every lone surrogate becomes one U+FFFD.
pub(crate) fn lossy(s: &Bound<'_, PyString>) -> String {
    if let Ok(v) = s.to_str() {
        return v.to_owned();
    }
    // utf-16 with surrogatepass keeps a lone surrogate as one unit; from_utf16_lossy turns each into U+FFFD.
    match s.call_method1("encode", ("utf-16-le", "surrogatepass")) {
        Ok(b) => match b.cast::<PyBytes>() {
            Ok(b) => {
                let units: Vec<u16> = b
                    .as_bytes()
                    .chunks(2)
                    .map(|c| u16::from_le_bytes([c[0], c.get(1).copied().unwrap_or(0)]))
                    .collect();
                String::from_utf16_lossy(&units)
            }
            Err(_) => s.to_string_lossy().into_owned(),
        },
        Err(_) => s.to_string_lossy().into_owned(),
    }
}

fn str_of(v: &Bound<'_, PyAny>) -> Option<String> {
    v.cast::<PyString>().ok().map(lossy)
}

fn str_is(v: &Bound<'_, PyAny>, s: &str) -> bool {
    v.cast::<PyString>()
        .is_ok_and(|p| p.to_string_lossy() == s)
}

/// str, or bytes / bytearray decoded as latin-1 (what HTTP header bytes are); `None` for anything else.
fn text_of(v: &Bound<'_, PyAny>) -> Option<String> {
    if let Ok(s) = v.cast::<PyString>() {
        return Some(lossy(s));
    }
    if let Ok(b) = v.cast::<PyBytes>() {
        return Some(b.as_bytes().iter().map(|&c| c as char).collect());
    }
    if let Ok(b) = v.cast::<PyByteArray>() {
        return Some(b.to_vec().into_iter().map(|c| c as char).collect());
    }
    None
}

/// `str(obj)` as lossy text; "" when `str()` raises.
pub(crate) fn display(v: &Bound<'_, PyAny>) -> String {
    match str_of(v) {
        Some(s) => s,
        None => v.str().map(|s| lossy(&s)).unwrap_or_default(),
    }
}

fn float_key(v: &Bound<'_, PyAny>) -> String {
    let r = v.repr().map(|s| lossy(&s)).unwrap_or_default();
    match r.as_str() {
        "nan" => "NaN".into(),
        "inf" => "Infinity".into(),
        "-inf" => "-Infinity".into(),
        _ => r,
    }
}

/// A Python object as a JSON value (see the module docs for the divergences from `json.dumps`).
pub(crate) fn to_value(o: &Bound<'_, PyAny>, depth: usize) -> Value {
    if o.is_none() {
        return Value::Null;
    }
    // bool before int: Python's bool is an int subclass.
    if o.is_instance_of::<PyBool>() {
        return Value::Bool(o.is_truthy().unwrap_or(false));
    }
    if let Ok(s) = o.cast::<PyString>() {
        return Value::String(lossy(s));
    }
    if o.is_instance_of::<PyInt>() {
        if let Ok(i) = o.extract::<i64>() {
            return Value::Number(i.into());
        }
        if let Ok(u) = o.extract::<u64>() {
            return Value::Number(u.into());
        }
        return match o.extract::<f64>().ok().and_then(Number::from_f64) {
            Some(n) => Value::Number(n),
            None => Value::String(display(o)),
        };
    }
    if o.is_instance_of::<PyFloat>() {
        return match o.extract::<f64>().ok().and_then(Number::from_f64) {
            Some(n) => Value::Number(n),
            None => Value::String(display(o)),
        };
    }
    if depth >= MAX_DEPTH {
        return Value::String(display(o));
    }
    if let Ok(l) = o.cast::<PyList>() {
        return Value::Array(l.iter().map(|x| to_value(&x, depth + 1)).collect());
    }
    if let Ok(t) = o.cast::<PyTuple>() {
        return Value::Array(t.iter().map(|x| to_value(&x, depth + 1)).collect());
    }
    if let Ok(d) = o.cast::<PyDict>() {
        let mut m = Map::new();
        for (k, v) in d.iter() {
            let key = if let Ok(s) = k.cast::<PyString>() {
                lossy(s)
            } else if k.is_none() {
                "null".into()
            } else if k.is_instance_of::<PyBool>() {
                if k.is_truthy().unwrap_or(false) {
                    "true"
                } else {
                    "false"
                }
                .into()
            } else if k.is_instance_of::<PyFloat>() {
                float_key(&k)
            } else {
                display(&k)
            };
            m.insert(key, to_value(&v, depth + 1));
        }
        return Value::Object(m);
    }
    Value::String(display(o))
}

fn field_str(inp: &Option<Bound<'_, PyDict>>, key: &Bound<'_, PyString>) -> Option<String> {
    inp.as_ref()
        .and_then(|i| dget(i, key))
        .and_then(|v| str_of(&v))
}

/// The tool-use rule (see the module docs) over a Python dict.
fn tool_use_from_dict(b: &Bound<'_, PyDict>) -> Option<ToolUse> {
    let py = b.py();
    if !dget(b, intern!(py, "type")).is_some_and(|t| str_is(&t, "tool_use")) {
        return None;
    }
    let id = str_of(&dget(b, intern!(py, "id"))?)?;
    let name = dget(b, intern!(py, "name"))
        .and_then(|v| str_of(&v))
        .unwrap_or_default();
    let inp = dget(b, intern!(py, "input")).and_then(|i| i.cast_into::<PyDict>().ok());
    Some(ToolUse {
        id,
        name,
        prompt: field_str(&inp, intern!(py, "prompt")),
        description: field_str(&inp, intern!(py, "description")),
        subagent_type: field_str(&inp, intern!(py, "subagent_type")),
    })
}

/// (role, is an OpenAI `tool` message).
fn role_of(d: &Bound<'_, PyDict>) -> (Role, bool) {
    let py = d.py();
    match dget(d, intern!(py, "role"))
        .as_ref()
        .and_then(|r| r.cast::<PyString>().ok())
    {
        Some(r) => match &*r.to_string_lossy() {
            "user" => (Role::User, false),
            "assistant" => (Role::Assistant, false),
            "tool" => (Role::Other, true),
            _ => (Role::Other, false),
        },
        None => (Role::Other, false),
    }
}

/// One message as the tracker sees it: same rules as `MessageView::from_json`, over a Python object.
fn message_view(msg: &Bound<'_, PyAny>) -> MessageView {
    let mut mv = MessageView {
        role: Role::Other,
        has_tool_result: false,
        texts: vec![],
        tool_uses: vec![],
    };
    let Ok(d) = msg.cast::<PyDict>() else {
        return mv;
    };
    let py = d.py();
    let (role, tool_role) = role_of(d);
    mv.role = role;
    mv.has_tool_result = tool_role;
    let Some(content) = dget(d, intern!(py, "content")) else {
        return mv;
    };
    if let Ok(s) = content.cast::<PyString>() {
        mv.texts.push(lossy(s));
    } else if let Ok(blocks) = content.cast::<PyList>() {
        for b in blocks.iter() {
            let Ok(b) = b.cast_into::<PyDict>() else {
                continue;
            };
            let Some(kind) = dget(&b, intern!(py, "type")) else {
                continue;
            };
            let Ok(kind) = kind.cast::<PyString>() else {
                continue;
            };
            match &*kind.to_string_lossy() {
                "text" => {
                    if let Some(t) = dget(&b, intern!(py, "text")).and_then(|t| str_of(&t)) {
                        mv.texts.push(t);
                    }
                }
                "tool_result" => mv.has_tool_result = true,
                "tool_use" if mv.role == Role::Assistant => {
                    if let Some(t) = tool_use_from_dict(&b) {
                        mv.tool_uses.push(t);
                    }
                }
                _ => {}
            }
        }
    }
    mv
}

/// Header pairs are tuples or lists of two.
fn header_pair<'py>(item: &Bound<'py, PyAny>) -> Option<(Bound<'py, PyAny>, Bound<'py, PyAny>)> {
    if let Ok(t) = item.cast::<PyTuple>() {
        return if t.len() == 2 {
            Some((t.get_item(0).ok()?, t.get_item(1).ok()?))
        } else {
            None
        };
    }
    if let Ok(l) = item.cast::<PyList>() {
        return if l.len() == 2 {
            Some((l.get_item(0).ok()?, l.get_item(1).ok()?))
        } else {
            None
        };
    }
    None
}

/// First valid session id in the headers. `Err` for a malformed header collection (treated as "no session").
fn session_header(headers: &Bound<'_, PyAny>) -> Result<Option<String>, ()> {
    if headers.is_none() {
        return Ok(None);
    }
    let it = headers.try_iter().map_err(|_| ())?;
    for item in it {
        let item = item.map_err(|_| ())?;
        let (k, v) = header_pair(&item).ok_or(())?;
        let Some(name) = text_of(&k) else { continue };
        if name.to_lowercase() == SESSION_HEADER {
            if let Some(sid) = text_of(&v).as_deref().and_then(canonical_uuid) {
                return Ok(Some(sid));
            }
        }
    }
    Ok(None)
}

fn user_id_of(data: &Bound<'_, PyAny>) -> Option<String> {
    let py = data.py();
    let d = data.cast::<PyDict>().ok()?;
    let md = dget(d, intern!(py, "metadata"))?;
    let md = md.cast::<PyDict>().ok()?;
    str_of(&dget(md, intern!(py, "user_id"))?)
}

fn first_message<'py>(messages: &Bound<'py, PyAny>) -> Option<Bound<'py, PyDict>> {
    let first = if let Ok(l) = messages.cast::<PyList>() {
        l.get_item(0).ok()?
    } else if let Ok(t) = messages.cast::<PyTuple>() {
        t.get_item(0).ok()?
    } else {
        return None;
    };
    first.cast_into::<PyDict>().ok()
}

/// `messages[0].content` (`""` when the first message is missing, not a dict or has no content).
fn first_content(messages: &Bound<'_, PyAny>) -> Value {
    let Some(first) = first_message(messages) else {
        return Value::String(String::new());
    };
    match dget(&first, intern!(first.py(), "content")) {
        Some(c) => to_value(&c, 0),
        None => Value::String(String::new()),
    }
}

fn request_view(
    headers: &Bound<'_, PyAny>,
    data: &Bound<'_, PyAny>,
    is_main: Option<bool>,
) -> RequestView {
    let py = data.py();
    let session_header = session_header(headers).ok().flatten();
    let Ok(d) = data.cast::<PyDict>() else {
        return RequestView {
            session_header,
            user_id: None,
            model: String::new(),
            is_main: is_main.unwrap_or(false),
            messages: vec![],
        };
    };
    let model = match dget(d, intern!(py, "model")) {
        Some(m) if m.is_truthy().unwrap_or(false) => display(&m),
        _ => String::new(),
    };
    let is_main = is_main.unwrap_or_else(|| {
        dget(d, intern!(py, "tools")).is_some_and(|t| t.is_truthy().unwrap_or(false))
    });
    let raw = dget(d, intern!(py, "messages")).and_then(|m| m.cast_into::<PyList>().ok());
    // The tracker never reads the first message's content (the conversation key is computed by the caller).
    let messages = match &raw {
        Some(l) => l.iter().map(|m| message_view(&m)).collect(),
        None => vec![],
    };
    RequestView {
        session_header,
        user_id: user_id_of(data),
        model,
        is_main,
        messages,
    }
}

fn context_dict<'py>(py: Python<'py>, c: &RunContext) -> Bound<'py, PyDict> {
    let entries: [(&str, Py<PyAny>); 18] = [
        ("run_id", obj(py, c.run_id.clone())),
        ("parent_run_id", obj(py, c.parent_run_id.clone())),
        ("tool_use_id", obj(py, c.tool_use_id.clone())),
        ("session_id", obj(py, c.session_id.clone())),
        ("turn_seq", obj(py, c.turn_seq.clone())),
        ("new_turn", obj(py, c.new_turn.clone())),
        ("first_request", obj(py, c.first_request.clone())),
        ("title", obj(py, c.title.clone())),
        ("prompt_kind", obj(py, c.prompt_kind.clone())),
        ("prompt_sender", obj(py, c.prompt_sender.clone())),
        ("human_turn", obj(py, c.human_turn.clone())),
        ("human_turns", obj(py, c.human_turns.clone())),
        ("agent_turns", obj(py, c.agent_turns.clone())),
        ("counted", obj(py, c.counted.clone())),
        ("first_for_model", obj(py, c.first_for_model.clone())),
        ("retry", obj(py, c.retry.clone())),
        ("agent_name", obj(py, c.agent_name.clone())),
        ("agent_type", obj(py, c.agent_type.clone())),
    ];
    entries.into_py_dict(py).expect("string keys")
}

/// The turn seed: calls the Python callable with the GIL; an exception, `bool` or non-int result is `None`.
fn make_seed(cb: Py<PyAny>) -> TurnSeed {
    Box::new(move |run_id: &str| {
        Python::attach(|py| {
            let r = cb.bind(py).call1((run_id,)).ok()?;
            if r.is_instance_of::<PyBool>() || !r.is_instance_of::<PyInt>() {
                return None;
            }
            r.extract::<i64>().ok().and_then(|v| u32::try_from(v).ok())
        })
    })
}

/// The run tracker. All methods keep the GIL (the work is sub-millisecond) and never call back into Python
/// while the tracker's lock is held.
#[pyclass(name = "RunIdentity", module = "context_compiler._core", frozen)]
pub struct PyRunIdentity {
    inner: RunIdentity,
}

#[pymethods]
impl PyRunIdentity {
    #[new]
    #[pyo3(signature = (max_tracked=10_000, turn_seed=None))]
    fn new(py: Python<'_>, max_tracked: usize, turn_seed: Option<Py<PyAny>>) -> Self {
        let seed = turn_seed.filter(|c| !c.is_none(py)).map(make_seed);
        PyRunIdentity {
            inner: RunIdentity::new(max_tracked, seed),
        }
    }

    /// Run of one request, as a dict with every `RunContext` field. `is_main=None` means "the body has tools".
    /// `workspace`: the request's workspace id; `None` or `ws_default` keep the workspace-free run ids.
    #[pyo3(signature = (headers, data, conv_key, count=true, is_main=None, workspace=None))]
    #[allow(clippy::too_many_arguments)] // the Python signature
    fn resolve<'py>(
        &self,
        py: Python<'py>,
        headers: &Bound<'py, PyAny>,
        data: &Bound<'py, PyAny>,
        conv_key: &Bound<'py, PyAny>,
        count: bool,
        is_main: Option<bool>,
        workspace: Option<&str>,
    ) -> Bound<'py, PyDict> {
        let view = request_view(headers, data, is_main);
        let ctx = self.inner.resolve_in(&view, &display(conv_key), count, workspace);
        context_dict(py, &ctx)
    }

    /// Remember Task/Agent tool_use blocks (raw dicts) issued by `run_id`. Never raises.
    fn note_spawns(&self, run_id: &Bound<'_, PyAny>, blocks: &Bound<'_, PyAny>) {
        let mut uses = vec![];
        if !blocks.is_none() {
            if let Ok(it) = blocks.try_iter() {
                for b in it {
                    let Ok(b) = b else { break };
                    if let Some(t) = b.cast::<PyDict>().ok().and_then(tool_use_from_dict) {
                        uses.push(t);
                    }
                }
            }
        }
        self.inner.note_spawns(&display(run_id), &uses);
    }
}

/// Python's `strip_reminders`: "" for a non-str.
#[pyfunction]
pub fn runs_strip_reminders(text: &Bound<'_, PyAny>) -> String {
    str_of(text)
        .map(|t| strip_reminders(&t))
        .unwrap_or_default()
}

/// sha256 prompt key of the reminder-stripped text ("" hashed for a non-str).
#[pyfunction]
pub fn runs_prompt_key(text: &Bound<'_, PyAny>) -> String {
    text::prompt_key(&str_of(text).unwrap_or_default())
}

/// Canonical (trimmed, lower-case) UUID of a str/bytes, else None.
#[pyfunction]
pub fn runs_canonical_uuid(value: &Bound<'_, PyAny>) -> Option<String> {
    text_of(value).as_deref().and_then(canonical_uuid)
}

/// Claude Code session id from headers (str/bytes pairs) and the request body. None if absent. Never raises.
#[pyfunction]
pub fn runs_session_id(headers: &Bound<'_, PyAny>, data: &Bound<'_, PyAny>) -> Option<String> {
    let header = session_header(headers).ok()?;
    ids::session_id(header.as_deref(), user_id_of(data).as_deref())
}

/// The conversation key under the caller's application (else principal); unchanged with neither (G2).
#[pyfunction]
pub fn runs_credential_conv_key(application: &str, principal: &str, conv_key: &str) -> String {
    ids::credential_conv_key(application, principal, conv_key)
}

/// uuid5 of the conversation key under the fallback namespace.
#[pyfunction]
pub fn runs_fallback_run_id(conv_key: &Bound<'_, PyAny>) -> String {
    ids::fallback_run_id(&display(conv_key))
}

/// uuid5 of a parent run id and a tool_use id; None when the parent is not a UUID.
#[pyfunction]
pub fn runs_child_run_id(
    parent: &Bound<'_, PyAny>,
    tool_use_id: &Bound<'_, PyAny>,
) -> Option<String> {
    ids::child_run_id(&display(parent), &display(tool_use_id))
}

/// Non-empty text pieces of a message, reminders removed.
#[pyfunction]
pub fn runs_message_texts(msg: &Bound<'_, PyAny>) -> Vec<String> {
    message_view(msg).stripped_texts()
}

/// A human prompt: a user message with text and no tool result.
#[pyfunction]
pub fn runs_is_user_text(msg: &Bound<'_, PyAny>) -> bool {
    message_view(msg).is_user_text()
}

fn is_chat(m: &Bound<'_, PyAny>) -> bool {
    m.cast::<PyDict>()
        .is_ok_and(|d| matches!(role_of(d), (Role::User | Role::Assistant, _)))
}

/// Number of user/assistant messages (0 for a non-list).
#[pyfunction]
pub fn runs_chat_length(messages: &Bound<'_, PyAny>) -> usize {
    messages
        .cast::<PyList>()
        .map_or(0, |l| l.iter().filter(|m| is_chat(m)).count())
}

/// Index of the last user/assistant message.
#[pyfunction]
pub fn runs_last_chat_index(messages: &Bound<'_, PyAny>) -> Option<usize> {
    let l = messages.cast::<PyList>().ok()?;
    (0..l.len())
        .rev()
        .find(|&i| l.get_item(i).is_ok_and(|m| is_chat(&m)))
}

/// Title of a message: whitespace collapsed, secrets redacted, at most 400 chars.
#[pyfunction]
pub fn runs_title(msg: &Bound<'_, PyAny>) -> String {
    message_view(msg).title()
}

/// (kind, sender) of a user message: human, agent_message, continued, notification, command_output, hook, nudge
/// or unknown. The sender is a cross-session message's `from` name; no text is returned.
#[pyfunction]
pub fn runs_classify_prompt(msg: &Bound<'_, PyAny>) -> (String, String) {
    let (k, s) = cc_runs::text::classify_prompt(&message_view(msg).stripped_texts());
    (k.to_string(), s)
}

/// `messages` as message views (an empty list for a non-list).
fn message_views(messages: &Bound<'_, PyAny>) -> Vec<MessageView> {
    messages.cast::<PyList>().map_or_else(|_| vec![], |l| l.iter().map(|m| message_view(&m)).collect())
}

/// (index, reminder-stripped text) of the human turn (cc_runs::text::human_turn), or None.
#[pyfunction]
pub fn runs_human_turn(messages: &Bound<'_, PyAny>) -> Option<(usize, String)> {
    cc_runs::text::human_turn(&message_views(messages))
}

/// (task text, prompt kind) of a request for BM25 compression and CBE (cc_runs::text::turn_task).
#[pyfunction]
#[pyo3(signature = (messages, is_subagent=false))]
pub fn runs_turn_task(messages: &Bound<'_, PyAny>, is_subagent: bool) -> (String, String) {
    let (t, k) = cc_runs::text::turn_task(&message_views(messages), is_subagent);
    (t, k.to_string())
}

/// (origin, sender) of a run from its first decisive prompt kind (see runs_classify_prompt).
#[pyfunction]
pub fn runs_run_origin(kind: &str, sender: &str, is_subagent: bool, client: &str) -> (String, String) {
    let (o, s) = cc_runs::text::run_origin(kind, sender, is_subagent, client);
    (o.to_string(), s)
}

/// Why a run's origin is `unknown` (`continued`, `hook`, `notification`, `nudge`, `no_prompt`); "" when it is decided.
#[pyfunction]
pub fn runs_run_origin_reason(kind: &str, sender: &str, is_subagent: bool, client: &str) -> String {
    cc_runs::text::run_origin_reason(kind, sender, is_subagent, client).to_string()
}

/// The path a run has after one more request (`proxy`, `embedded`, `gateway`, `hybrid`; None = no path recorded).
#[pyfunction]
pub fn runs_path_merge(current: Option<&str>, new: Option<&str>) -> Option<String> {
    cc_runs::path::merge_words(current, new).map(str::to_string)
}

/// The title a stored run title should have (None when it is already good).
#[pyfunction]
pub fn runs_repair_title(stored: &str, client: &str, started_epoch_s: i64) -> Option<String> {
    cc_runs::text::repair_title(stored, client, started_epoch_s)
}

/// "<client> session . Oct 14 10:30" for a run with no human text.
#[pyfunction]
pub fn runs_fallback_title(client: &str, started_epoch_s: i64) -> String {
    cc_runs::text::fallback_title(client, started_epoch_s)
}

/// (name, type) of a Task/Agent tool_use input.
#[pyfunction]
pub fn runs_agent_label(inp: &Bound<'_, PyAny>) -> (String, String) {
    let py = inp.py();
    let Ok(d) = inp.cast::<PyDict>() else {
        return (String::new(), String::new());
    };
    let get = |k: &Bound<'_, PyString>| dget(d, k).and_then(|v| str_of(&v));
    text::agent_label(
        get(intern!(py, "description")).as_deref(),
        get(intern!(py, "subagent_type")).as_deref(),
    )
}

/// The proxy's conversation key of a request's `messages`.
#[pyfunction]
pub fn runs_conversation_key(messages: &Bound<'_, PyAny>) -> String {
    ids::conversation_key(&first_content(messages))
}

/// The runtime (in-process interceptor) conversation key of a request's `messages`: keyed on the first
/// non-system message (OpenAI-style input starts with the system message). See
/// `cc_runs::ids::conversation_key_for_runtime`.
#[pyfunction]
pub fn runs_conversation_key_for_runtime(messages: &Bound<'_, PyAny>) -> String {
    let items: Vec<Bound<'_, PyAny>> = if let Ok(l) = messages.cast::<PyList>() {
        l.iter().collect()
    } else if let Ok(t) = messages.cast::<PyTuple>() {
        t.iter().collect()
    } else {
        vec![]
    };
    let py = messages.py();
    let roles = items.iter().map(|m| {
        m.cast::<PyDict>()
            .ok()
            .and_then(|d| dget(d, intern!(py, "role")))
            .and_then(|r| r.extract::<String>().ok())
    });
    let content = ids::runtime_key_index(roles)
        .and_then(|i| items[i].cast::<PyDict>().ok().cloned())
        .map(|d| match dget(&d, intern!(py, "content")) {
            Some(c) => to_value(&c, 0),
            None => Value::String(String::new()),
        })
        .unwrap_or_else(|| Value::String(String::new()));
    ids::conversation_key(&content)
}

/// Replace API keys, tokens and auth header values with a marker (a non-str is returned as is).
#[pyfunction]
pub fn runs_redact_secrets(py: Python<'_>, text: &Bound<'_, PyAny>) -> Py<PyAny> {
    match str_of(text) {
        Some(t) => redact_secrets(&t).to_pyany(py),
        None => text.clone().unbind(),
    }
}

/// Turn-number repair plan of one run: `boots_ms` proxy start times, `rows` (created_at ms, turn_seq), only
/// epochs starting before `before_ms`. `applied`: (epoch start ms or None for the epoch before the first boot,
/// offset) of epochs already repaired; their rows are mapped back to the original numbers and they are left out
/// of the plan (`cc_runs::repair::plan_unapplied`). One dict per epoch: start_ms (None for the epoch before the
/// first boot), end_ms (None for the last), offset, min_turn, max_turn, new_max_turn.
#[pyfunction]
#[pyo3(signature = (boots_ms, rows, before_ms, applied=None))]
pub fn runs_repair_plan(
    py: Python<'_>,
    boots_ms: Vec<i64>,
    rows: Vec<(i64, u32)>,
    before_ms: i64,
    applied: Option<Vec<(Option<i64>, u32)>>,
) -> PyResult<Vec<Py<PyAny>>> {
    let applied: Vec<(i64, u32)> =
        applied.unwrap_or_default().into_iter().map(|(s, o)| (s.unwrap_or(i64::MIN), o)).collect();
    let mut out = Vec::new();
    for s in cc_runs::repair::plan_unapplied(&boots_ms, &rows, before_ms, &applied) {
        let d = PyDict::new(py);
        d.set_item("start_ms", (s.start_ms != i64::MIN).then_some(s.start_ms))?;
        d.set_item("end_ms", (s.end_ms != i64::MAX).then_some(s.end_ms))?;
        d.set_item("offset", s.offset)?;
        d.set_item("min_turn", s.min_turn)?;
        d.set_item("max_turn", s.max_turn)?;
        d.set_item("new_max_turn", s.new_max_turn())?;
        out.push(d.to_pyany(py));
    }
    Ok(out)
}

fn obj<'py, T: IntoPyObject<'py>>(py: Python<'py>, v: T) -> Py<PyAny> {
    v.to_pyany(py)
}

/// (display name, source type) of a tool_use from its string parts (`cc_runs::spans::classify_parts`).
#[pyfunction]
#[pyo3(signature = (name=None, subagent_type=None, description=None))]
pub fn runs_classify_span(name: Option<&str>, subagent_type: Option<&str>, description: Option<&str>) -> (String, String) {
    let (l, s) = cc_runs::spans::classify_parts(name, subagent_type, description);
    (l, s.to_string())
}

/// The legacy tracker's tool-span book (`cc_runs::spans::SpanBook`). Times come from the caller: `now` wall
/// seconds, `now_ns` a monotonic nanosecond counter. Thread-safe.
#[pyclass(name = "SpanBook", module = "context_compiler._core", frozen)]
pub struct PySpanBook {
    inner: std::sync::Mutex<cc_runs::spans::SpanBook>,
}

impl PySpanBook {
    fn book(&self) -> std::sync::MutexGuard<'_, cc_runs::spans::SpanBook> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }
}

#[pymethods]
impl PySpanBook {
    #[new]
    fn new() -> Self {
        PySpanBook { inner: std::sync::Mutex::new(cc_runs::spans::SpanBook::new()) }
    }

    fn known(&self, tool_use_id: &str) -> bool {
        self.book().known(tool_use_id)
    }

    fn mark_issued(&self, tool_use_id: &str, now_ns: i64) {
        self.book().mark_issued(tool_use_id, now_ns)
    }

    /// Start of the newly opened span, or None (empty or known id).
    #[allow(clippy::too_many_arguments)]
    fn open(&self, tool_use_id: &str, span_id: &str, name: &str, source: &str, run: &str, now: f64, now_ns: i64)
            -> Option<f64> {
        self.book().open(tool_use_id, span_id, name, source, run, now, now_ns)
    }

    fn tool_name(&self, tool_use_id: &str) -> String {
        self.book().tool_name(tool_use_id).to_string()
    }

    fn tool_source(&self, tool_use_id: &str) -> String {
        self.book().tool_source(tool_use_id).to_string()
    }

    fn result_span(&self, tool_use_id: &str) -> Option<String> {
        self.book().result_span(tool_use_id).map(str::to_string)
    }

    fn tool_duration_ms(&self, tool_use_id: &str, now_ns: i64) -> Option<f64> {
        self.book().tool_duration_ms(tool_use_id, now_ns)
    }

    /// (span id, name, start, elapsed) of the closed span, or None (unknown or already closed id).
    fn finish_result(&self, tool_use_id: &str, now: f64, now_ns: i64) -> Option<(String, String, f64, f64)> {
        self.book().finish_result(tool_use_id, now, now_ns).map(|c| (c.span_id, c.name, c.start, c.elapsed))
    }
}
