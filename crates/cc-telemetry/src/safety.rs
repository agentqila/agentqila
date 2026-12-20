//! The allow-rule safety policy: which (tool, command class) pairs may ever be suggested as a Claude Code
//! `permissions.allow` entry. Defined once, next to the classifier; the Python Advisor asks it.
//!
//! Allowlists decide: a Bash class is suggested only when [`command_class`](crate::classify::command_class) can
//! produce it and it is on [`SUGGESTIBLE_CLASSES`]; a non-MCP tool only when it is on [`SUGGESTIBLE_TOOLS`]; an MCP
//! tool only when its name starts with a read verb ([`MCP_READ_VERBS`]) at a word boundary and no later word joins
//! or mutates ([`MCP_DENY_WORDS`]). Everything else, including anything unknown, is never suggested. The deny lists
//! below document the reasoning and are cross-checked against the allowlists by the tests; they do not decide.
use crate::catalog::{COMMAND_VOCAB, GIT_SUBCOMMANDS};

/// Bash command classes that may be suggested: read-only listing and reading, and read-only git. A suggested rule
/// covers every argument (`Bash(<class>:*)`), so a class is listed only when none of its flags writes a file,
/// deletes, reaches the network or runs another program (checked against GNU/BSD options: `ls`, `cat`, `head`,
/// `tail` (`-f` only follows), `wc` (`--files0-from` only reads), `grep`, `git status`, `git blame`, `git rev-parse`).
/// The classes left out, each for a flag, are listed in [`NEVER_SUGGEST_CLASSES`].
pub const SUGGESTIBLE_CLASSES: [&str; 9] =
    ["ls", "cat", "head", "tail", "wc", "grep", "git status", "git blame", "git rev-parse"];
/// Non-Bash, non-MCP tools that may be suggested. The read-only built-ins (Read, Grep, Glob, LS, NotebookRead) are
/// not here because Claude Code never prompts for them ([`NO_PROMPT_TOOLS`]); WebFetch is never suggested (network
/// reach and prompt injection from fetched pages).
pub const SUGGESTIBLE_TOOLS: [&str; 1] = ["WebSearch"];
/// MCP tool verbs that read. The verb must be the tool name's first word (`get_issue`, `getIssue`, `get-issue`,
/// `get`); `query` and `fetch` are not here (they run queries or reach the network).
pub const MCP_READ_VERBS: [&str; 6] = ["get", "list", "read", "search", "describe", "show"];
/// Words that, anywhere after the read verb in an MCP tool name, make it never suggested: conjunctions (a second
/// action: `get_and_delete`, `get_or_create`) and mutating verbs (`read_write`).
pub const MCP_DENY_WORDS: [&str; 74] = [
    "and", "or", "then", "delete", "del", "remove", "rm", "create", "update", "write", "set", "put", "post", "patch",
    "send", "run", "exec", "execute", "eval", "replace", "destroy", "drop", "kill", "push", "merge", "close", "edit",
    "modify", "insert", "upsert", "move", "rename", "apply", "deploy", "invoke", "call", "trigger", "start", "stop",
    "restart", "reset", "clear", "purge", "upload", "publish", "commit", "overwrite", "add", "append", "save",
    "store", "archive", "revoke", "grant", "approve", "submit", "cancel", "unlink", "wipe", "sync", "import",
    "install", "uninstall", "assign", "mark", "toggle", "enable", "disable", "lock", "unlock", "terminate", "scale",
    "transfer", "acquire",
];

/// Documentation and cross-check only (see the module docs): Bash classes never suggested because they delete,
/// move, write, reach the network, install, build or run arbitrary code, or are unknown. The read-like classes that
/// are here anyway, each for one flag a `Bash(<class>:*)` rule would also allow, are commented.
pub const NEVER_SUGGEST_CLASSES: [&str; 64] = [
    "rm", "mv", "cp", "mkdir", "touch", "chmod", "tar", "curl", "wget", "ssh", "scp", "psql", "terraform", "docker",
    "kubectl", "gh", "npm", "pnpm", "yarn", "pip", "uv", "cargo", "go", "make", "mvn", "gradle", "dotnet", "java",
    "python", "node", "npx", "bash", "sh", "powershell", "sed", "awk", "echo", "cd", "git push", "git pull",
    "git fetch", "git checkout", "git switch", "git merge", "git rebase", "git reset", "git restore", "git stash",
    "git clean", "git tag", "git remote", "git clone", "git init", "git worktree", "git cherry-pick",
    "git other", "other",
    "find",       // -delete, -exec run or remove anything
    "git branch", // -D / -m delete or rename branches
    "rg",         // --pre <command> runs an arbitrary program per file
    "git diff",   // --output=<file> writes any path; --ext-diff runs a program
    "git log",    // --output=<file> writes any path
    "git show",   // --output=<file> writes any path
    "pytest",     // --basetemp=<dir> clears any directory; --junitxml=<path> writes; -p loads any plugin
];
/// Documentation only: tools never suggested (no paths are recorded, so "inside the project" cannot be checked).
pub const NEVER_SUGGEST_TOOLS: [&str; 4] = ["Write", "Edit", "MultiEdit", "NotebookEdit"];
/// Tools Claude Code never prompts for (nothing to suggest).
pub const NO_PROMPT_TOOLS: [&str; 9] = ["Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite", "Task", "Agent", "ExitPlanMode"];

/// A class [`command_class`](crate::classify::command_class) can produce (exact text).
fn is_command_class(cls: &str) -> bool {
    match cls.strip_prefix("git ") {
        Some(sub) => GIT_SUBCOMMANDS.contains(&sub) || sub == "other",
        None => cls == "other" || (cls != "git" && COMMAND_VOCAB.contains(&cls)),
    }
}

/// The words of an MCP tool name, lowercased: split on every non-alphanumeric character, at camelCase humps
/// (`getIssue` -> get, issue) and at acronym ends (`getIDAndOverwrite` -> get, id, and, overwrite).
fn words(name: &str) -> Vec<String> {
    let chars: Vec<char> = name.chars().collect();
    let mut out: Vec<String> = Vec::new();
    let mut cur = String::new();
    for (i, &c) in chars.iter().enumerate() {
        if !c.is_ascii_alphanumeric() {
            out.extend((!cur.is_empty()).then(|| std::mem::take(&mut cur)));
            continue;
        }
        if c.is_ascii_uppercase() && i > 0 && !cur.is_empty() {
            let prev = chars[i - 1];
            let next_lower = chars.get(i + 1).is_some_and(|n| n.is_ascii_lowercase());
            if prev.is_ascii_lowercase() || prev.is_ascii_digit() || (prev.is_ascii_uppercase() && next_lower) {
                out.push(std::mem::take(&mut cur));
            }
        }
        cur.push(c.to_ascii_lowercase());
    }
    out.extend((!cur.is_empty()).then_some(cur));
    out
}

/// `mcp__<server>__<tool>` whose tool name reads (see [`MCP_READ_VERBS`], [`MCP_DENY_WORDS`]).
fn mcp_reads(rest: &str) -> bool {
    let mut parts = rest.split("__");
    let (Some(server), Some(tool), None) = (parts.next(), parts.next(), parts.next()) else { return false };
    // fail closed: the entry is pasted into permissions.allow verbatim, so both parts must be plain ASCII
    // identifiers (no glob `*`, no `(`, no spaces, no non-ASCII lookalikes)
    let ident = |p: &str| !p.is_empty() && p.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-');
    if !ident(server) || !ident(tool) {
        return false;
    }
    let w = words(tool);
    match w.split_first() {
        Some((first, more)) => {
            MCP_READ_VERBS.contains(&first.as_str()) && !more.iter().any(|x| MCP_DENY_WORDS.contains(&x.as_str()))
        }
        None => false,
    }
}

/// The `permissions.allow` entry for (tool, class), or None when it must never be suggested.
pub fn allow_entry(tool: &str, cls: &str) -> Option<String> {
    if tool == "Bash" {
        return (is_command_class(cls) && SUGGESTIBLE_CLASSES.contains(&cls)).then(|| format!("Bash({cls}:*)"));
    }
    if let Some(rest) = tool.strip_prefix("mcp__") {
        return mcp_reads(rest).then(|| tool.to_string());
    }
    SUGGESTIBLE_TOOLS.contains(&tool).then(|| tool.to_string())
}
