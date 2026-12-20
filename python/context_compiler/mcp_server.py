"""
AgentQila MCP Server

Exposes the AgentQila as tools for Claude Code and other MCP clients.

Tools:
  - compress: Compress text, returns compressed output + stats
  - cc_describe_agent, agent__<app>__<agent>: discover the workspace's registered agents (read-only; see "Agent
    discovery" below). Only when CC_URL, CC_TOKEN and CC_WORKSPACE name a control plane.
  - compress_url: Fetch URL, extract HTML, compress
  - analyze_pii: Scan text for PII/secrets
  - explain: Compress with full explanation of what was removed and why

Setup in Claude Code:
  Add to settings.json → mcpServers:
  {
    "context-compiler": {
      "command": "python",
      "args": ["-m", "context_compiler.mcp_server"]
    }
  }

Or run standalone: python -m context_compiler.mcp_server
"""
from __future__ import annotations
import json
import sys
import urllib.request

from context_compiler._version import VERSION


def get_compiler():
    """Lazy-init the compiler."""
    from context_compiler import ContextCompiler, load_preset
    hotlist = load_preset("india")
    return ContextCompiler(level="O2", min_quality=0.98, safety=True, redact_pii=True, hotlist=hotlist)


_cc = None
def cc():
    global _cc
    if _cc is None:
        _cc = get_compiler()
    return _cc


# ── Tool implementations ─────────────────────────────────────────

def tool_compress(text: str, task: str = "", level: str = "O2") -> dict:
    """Compress text through AgentQila."""
    if not text:
        return {"output": "", "stats": {}}

    result = cc().compile(text, task=task or None)
    output = result.output.strip()

    return {
        "output": output,
        "stats": {
            "input_tokens": result.stats.input_tokens,
            "output_tokens": result.stats.output_tokens,
            "compression_ratio": round(result.stats.compression_ratio, 4),
            "quality_score": round(result.stats.quality_score, 4),
            "savings_pct": round((1 - result.stats.compression_ratio) * 100, 1),
            "pii_detected": result.safety.pii_count,
            "secrets_detected": result.safety.secrets_count,
            "passes_run": list(result.stats.passes_run),
            "latency_ms": round(result.stats.latency_ms, 2),
        },
    }


def tool_compress_url(url: str) -> dict:
    """Fetch URL, extract content via Rust HTML extractor, compress."""
    if not url:
        return {"error": "No URL provided"}

    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_html = resp.read().decode("utf-8", errors="replace")

        raw_chars = len(raw_html)
        result = cc().compile(raw_html, task="extract and analyze web content")
        output = result.output.strip()

        return {
            "output": output,
            "raw_html_chars": raw_chars,
            "extracted_chars": len(output),
            "savings_pct": round((1 - len(output) / max(raw_chars, 1)) * 100, 1),
            "stats": {
                "input_tokens": result.stats.input_tokens,
                "output_tokens": result.stats.output_tokens,
                "pii_detected": result.safety.pii_count,
            },
        }
    except Exception as e:
        return {"error": str(e)}


def tool_analyze_pii(text: str) -> dict:
    """Scan text for PII and secrets without compressing."""
    if not text:
        return {"pii_count": 0, "secrets_count": 0, "clean": True}

    from context_compiler import ContextCompiler, load_preset
    scanner = ContextCompiler(level="O0", safety=True, redact_pii=True, hotlist=load_preset("india"))
    result = scanner.compile(text)

    return {
        "pii_count": result.safety.pii_count,
        "secrets_count": result.safety.secrets_count,
        "clean": result.safety.is_clean,
        "redacted_output": result.output.strip(),
    }


def tool_explain(text: str, task: str = "") -> dict:
    """Compress with full explanation of what was removed."""
    if not text:
        return {"output": "", "explanation": []}

    result = cc().compile(text, task=task or None)
    output = result.output.strip()

    # Diff: what was removed vs kept
    input_lines = set(l.strip() for l in text.split("\n") if l.strip())
    output_lines = set(l.strip() for l in output.split("\n") if l.strip())
    removed = sorted(input_lines - output_lines)
    kept = sorted(input_lines & output_lines)

    return {
        "output": output,
        "stats": {
            "input_tokens": result.stats.input_tokens,
            "output_tokens": result.stats.output_tokens,
            "savings_pct": round((1 - result.stats.compression_ratio) * 100, 1),
            "quality_score": round(result.stats.quality_score, 4),
            "pii_detected": result.safety.pii_count,
        },
        "explanation": {
            "kept_lines": len(kept),
            "removed_lines": len(removed),
            "removed": removed[:20],
            "kept": kept[:20],
        },
    }


# ── Agent discovery (read-only) ──────────────────────────────────
# A client (Claude Code) discovers the workspace's registered agents as MCP tools named `agent__<app>__<agent>`.
# Metadata only: what the control plane's own API returns to this credential (the workspace and role checks and the A2A
# access decision `agent_decide` run there, in Rust; nothing is decided here). A tool *invokes* an agent only when the
# agent is also registered at the A2A gateway and that decision allows this caller (`may_call`): the message then goes
# to `<CC_PROXY_URL>/a2a/<workspace>/<agent>`, where the gateway decides, scans and records it. Never a credential,
# endpoint or card URL.
#
# Environment: CC_URL (the dashboard), CC_WORKSPACE, CC_TOKEN (the dashboard credential the person signs in with: the
# dashboard API accepts dashboard sessions only), CC_PROXY_URL and CC_GATEWAY_TOKEN (a workspace token or service
# principal access token for the A2A gateway; defaults to CC_TOKEN). Without CC_URL/CC_TOKEN/CC_WORKSPACE the server is
# exactly the four compression tools.
import os
import re

_TOOL_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def _tool_name(app: str, agent: str) -> str:
    return ("agent__" + _TOOL_CHARS.sub("_", app) + "__" + _TOOL_CHARS.sub("_", agent))[:64]


def agents_view(applications: dict, a2a: dict) -> list:
    """[{tool, application, application_id, environment, agent, status, invocable, a2a_status}] from the two dashboard
    answers (`GET /api/w/<ws>/applications`, `GET /api/w/<ws>/agents`)."""
    callable_ = {a["name"]: a for a in (a2a or {}).get("agents", []) if a.get("may_call") is True}
    out, matched = [], set()
    for app in (applications or {}).get("applications", []):
        if app.get("status") != "active":
            continue
        for agent in sorted(app.get("agents") or {}):
            remote = callable_.get(agent)
            if remote:
                matched.add(agent)
            out.append({"tool": _tool_name(app["name"], agent), "application": app["name"],
                        "application_id": app.get("application_id"), "environment": app.get("environment"),
                        "agent": agent, "status": app["status"], "invocable": remote is not None,
                        "a2a_status": remote["status"] if remote else None})
    for name, remote in callable_.items():
        if name not in matched:  # a callable A2A agent no application registers: listed under the pseudo application `a2a`
            out.append({"tool": _tool_name("a2a", name), "application": "a2a", "application_id": None, "environment": None,
                        "agent": name, "status": remote["status"], "invocable": True, "a2a_status": remote["status"]})
    return out


def agent_tools(view: list) -> list:
    return [{"name": a["tool"],
             "description": (f"Agent {a['agent']} of application {a['application']}"
                             + (" (invocable through the A2A gateway: pass a message)." if a["invocable"]
                                else ": discovery only, no invocable endpoint registered.")),
             "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}},
             "annotations": {"readOnlyHint": True, "openWorldHint": False}} for a in view]


DESCRIBE_TOOL = {"name": "cc_describe_agent",
                 "description": "Describe a registered agent (read-only metadata): application, environment, status and whether it is invocable.",
                 "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
                 "annotations": {"readOnlyHint": True, "openWorldHint": False}}


def describe_agent(view: list, name: str) -> dict:
    for a in view:
        if a["tool"] == name:
            return {k: a[k] for k in ("tool", "application", "application_id", "environment", "agent", "status",
                                      "invocable", "a2a_status")}
    return {"error": "unknown_agent"}


def call_agent_tool(view: list, name: str, args: dict, invoke=None) -> dict:
    """The metadata of the agent; plus its answer when it is invocable and a message was given. `invoke(agent, text)` sends
    the message through the A2A gateway and returns the answer text (or raises)."""
    out = describe_agent(view, name)
    if out.get("invocable") and invoke is not None and isinstance(args.get("message"), str) and args["message"]:
        out["answer"] = invoke(out["agent"], args["message"])
    return out


def _control_plane():
    url, token, ws = (os.environ.get(k, "").rstrip("/") for k in ("CC_URL", "CC_TOKEN", "CC_WORKSPACE"))
    return (url, token, ws) if url and token and ws else None


def _fetch(path: str, cp: tuple) -> dict:
    req = urllib.request.Request(cp[0] + path, headers={"Authorization": "Bearer " + cp[1], "X-CC-Workspace": cp[2]})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def _agents_now() -> list:
    cp = _control_plane()
    if cp is None:
        return []
    try:
        return agents_view(_fetch(f"/api/w/{cp[2]}/applications", cp), _fetch(f"/api/w/{cp[2]}/agents", cp))
    except Exception:  # noqa: BLE001 - discovery is optional: the compression tools stay available
        return []


def _invoke_via_gateway(agent: str, text: str) -> str:
    cp, proxy = _control_plane(), os.environ.get("CC_PROXY_URL", "").rstrip("/")
    if cp is None or not proxy:
        raise RuntimeError("set CC_PROXY_URL to invoke an agent through the A2A gateway")
    body = {"jsonrpc": "2.0", "id": "1", "method": "SendMessage",
            "params": {"message": {"role": "ROLE_USER", "messageId": "m1", "parts": [{"text": text}]}}}
    req = urllib.request.Request(f"{proxy}/a2a/{cp[2]}/{agent}", data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + (os.environ.get("CC_GATEWAY_TOKEN") or cp[1]), "A2A-Version": "1.0",
        "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read())
    if "error" in data:
        info = (data["error"].get("data") or [{}])[0]
        return "refused: " + str(info.get("reason") or data["error"].get("message"))
    task = (data.get("result") or {}).get("task") or {}
    return "".join(p.get("text", "") for a in task.get("artifacts") or [] for p in a.get("parts") or [])


# ── MCP Protocol ─────────────────────────────────────────────────

TOOLS = [
    {
        "name": "cc_compress",
        "description": "Compress text through AgentQila. Reduces token usage while preserving meaning. Handles code, prose, HTML, logs, CSV, JSON. Returns compressed output + stats (tokens saved, quality score, PII detected).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to compress"},
                "task": {"type": "string", "description": "Optional task context for relevance scoring", "default": ""},
            },
            "required": ["text"],
        },
    },
    {
        "name": "cc_compress_url",
        "description": "Fetch a URL, extract article content from HTML (strips nav/ads/boilerplate), and compress. Returns clean extracted text + savings percentage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL to fetch and compress"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "cc_analyze_pii",
        "description": "Scan text for PII (email, phone, Aadhaar, SSN, etc.) and secrets (API keys, passwords). Returns count of detections and redacted output.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to scan for PII/secrets"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "cc_explain",
        "description": "Compress text and explain what was removed and why. Shows kept vs removed lines for transparency.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to compress with explanation"},
                "task": {"type": "string", "description": "Optional task context", "default": ""},
            },
            "required": ["text"],
        },
    },
]


def handle_request(request: dict) -> dict:
    """Handle a JSON-RPC request."""
    method = request.get("method", "")
    req_id = request.get("id")
    params = request.get("params", {})

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": "context-compiler",
                    "version": VERSION,
                },
            },
        }

    elif method == "notifications/initialized":
        return None  # no response for notifications

    elif method == "tools/list":
        extra = [DESCRIBE_TOOL] + agent_tools(_agents_now()) if _control_plane() else []
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": TOOLS + extra},
        }

    elif method == "tools/call":
        tool_name = params.get("name", "")
        args = params.get("arguments", {})

        try:
            if tool_name == "cc_compress":
                result = tool_compress(args.get("text", ""), args.get("task", ""))
            elif tool_name == "cc_compress_url":
                result = tool_compress_url(args.get("url", ""))
            elif tool_name == "cc_analyze_pii":
                result = tool_analyze_pii(args.get("text", ""))
            elif tool_name == "cc_explain":
                result = tool_explain(args.get("text", ""), args.get("task", ""))
            elif tool_name == "cc_describe_agent":
                result = describe_agent(_agents_now(), args.get("name", ""))
            elif tool_name.startswith("agent__"):
                result = call_agent_tool(_agents_now(), tool_name, args, invoke=_invoke_via_gateway)
            else:
                result = {"error": f"Unknown tool: {tool_name}"}

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, indent=2)}],
                    "isError": "error" in result,
                },
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(e)})}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main():
    """Run the MCP server on stdin/stdout."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            response = handle_request(request)
            if response is not None:
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()
        except json.JSONDecodeError:
            pass
        except Exception as e:
            error_response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32603, "message": str(e)},
            }
            sys.stdout.write(json.dumps(error_response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
