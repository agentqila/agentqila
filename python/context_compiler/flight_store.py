"""Flight metadata host I/O. Rust validates and assembles every persisted payload."""
import json
import time
import uuid
from context_compiler import _core, rule_history

MAX_EVENTS = 256
MAX_BYTES = 128 * 1024
MAX_REQUESTS = 200  # bounded structural payload, including up to 512 message positions per request


def _note(trace, kind, run_id, mode, **fields):
    if not getattr(trace, "enabled", False):
        return
    events = getattr(trace, "flight_events", None)
    if events is None:
        trace.flight_events = events = []
    if len(events) >= MAX_EVENTS:
        trace.flight_dropped = getattr(trace, "flight_dropped", 0) + 1
        return
    identity = getattr(trace, "identity", None) or {}
    event = json.loads(_core.flight_record(json.dumps({"event_id":trace.request_id if kind=="request" else str(uuid.uuid4()),
        "request_id":trace.request_id,"run_id":run_id,"mode":mode,"workspace":identity.get("workspace"),
        "observed_at":getattr(trace,"started_at",time.time()) if kind=="request" else time.time(),"kind":kind,**fields}), rule_history.configured_key()))
    size = len(json.dumps(event).encode())
    total = getattr(trace, "flight_bytes", 0)
    if total + size > MAX_BYTES:
        trace.flight_dropped = getattr(trace, "flight_dropped", 0) + 1
        return
    trace.flight_bytes = total + size
    events.append(event)


def note_request(trace, data, family, run_id, mode):
    messages = []
    if data.get("system"):
        messages.append({"role":"system","blocks":len(data["system"]) if isinstance(data["system"],list) else 1})
    source = data.get("input") if family=="openai_responses" else data.get("messages")
    if isinstance(source,str):
        messages.append({"role":"user","blocks":1})
    elif isinstance(source,list):
        for item in source[:512]:
            if isinstance(item,dict):
                role = item.get("role", "")
                if item.get("type") == "function_call_output": role = "tool"
                elif item.get("type") in ("function_call","reasoning"): role = "assistant"
                content = item.get("content")
                messages.append({"role":str(role)[:64],"blocks":len(content) if isinstance(content,list) else 1})
    _note(trace,"request",run_id,mode,family=family,messages=messages,truncated=isinstance(source,list) and len(source)>512)


def note_tool(trace, call_id, phase, run_id, mode, *, is_error=False, provider_result=False):
    _note(trace,phase,run_id,mode,call_id=str(call_id or "")[:4096],is_error=is_error is True,provider_result=provider_result)


def write(conn, events):
    for event in events:
        conn.execute("""INSERT INTO cc_flight_events (workspace_id,event_id,request_id,run_id,observed_at,payload)
            VALUES (%s,%s::uuid,%s::uuid,%s::uuid,to_timestamp(%s),%s::jsonb) ON CONFLICT DO NOTHING""",
            (event["workspace_id"],event["event_id"],event["request_id"],event["run_id"],event["observed_at"],json.dumps(event["payload"])))


def _rows(conn, sql, ids):
    result=conn.execute(sql, ids if isinstance(ids,dict) else (ids,))
    names=[c.name for c in result.description]
    return [dict(zip(names,row)) for row in result.fetchall()]


def read(conn, ids, *, workspace=None):
    runs_truncated = len(ids) > 1000
    ids = ids[:1000]
    requests=_rows(conn,"""WITH requests AS (
        SELECT request_id,run_id,created_at AS recorded_at FROM cc_context_manifest WHERE run_id=ANY(%s::uuid[]) AND (%(workspace)s::text IS NULL OR workspace_id=%(workspace)s)
        UNION ALL SELECT request_id,run_id,observed_at FROM cc_flight_events WHERE run_id=ANY(%s::uuid[]) AND (%(workspace)s::text IS NULL OR workspace_id=%(workspace)s)
        UNION ALL SELECT request_id,run_id,created_at FROM cc_trace_steps WHERE run_id=ANY(%s::uuid[])
        UNION ALL SELECT request_id,run_id,created_at FROM cc_llm_usage WHERE run_id=ANY(%s::uuid[]))
        SELECT request_id::text,run_id::text,EXTRACT(EPOCH FROM MIN(recorded_at))::float8 AS recorded_at
        FROM requests WHERE request_id IS NOT NULL GROUP BY request_id,run_id ORDER BY MIN(recorded_at) LIMIT 201""".replace("ANY(%s::uuid[])","ANY(%(ids)s::uuid[])"), {"ids":ids,"workspace":workspace})
    events=_rows(conn,"SELECT request_id::text,payload,EXTRACT(EPOCH FROM observed_at)::float8 AS observed_at FROM cc_flight_events WHERE run_id=ANY(%(ids)s::uuid[]) AND request_id=ANY(%(requests)s::uuid[]) AND (%(workspace)s::text IS NULL OR workspace_id=%(workspace)s) ORDER BY observed_at,event_id LIMIT 5000",{"ids":ids,"requests":[r["request_id"] for r in requests[:MAX_REQUESTS]],"workspace":workspace})
    stages=_rows(conn,"SELECT request_id::text,seq,component,action,tokens_before,tokens_after,duration_ms FROM cc_trace_steps WHERE run_id=ANY(%s::uuid[]) ORDER BY request_id,seq LIMIT 5000",ids)
    policies=_rows(conn,"""SELECT f.correlation_id::text AS request_id,f.rule_digest,f.rule_version,f.tool_call_ref,f.outcome,f.trigger,
        (v.digest IS NOT NULL) AS history_available FROM cc_rule_firings f LEFT JOIN cc_rule_versions v ON v.digest=f.rule_digest
        WHERE f.run_id=ANY(%s::uuid[]) ORDER BY f.created_at,f.id LIMIT 5000""",ids)
    usage=_rows(conn,"SELECT request_id::text,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,latency_ms,estimated FROM cc_llm_usage WHERE run_id=ANY(%s::uuid[]) ORDER BY created_at,id LIMIT 5000",ids)
    return json.loads(_core.flight_build(json.dumps({"runs":ids,"requests":requests[:MAX_REQUESTS],"events":events,"stages":stages,"policies":policies,"usage":usage,
        "truncated":runs_truncated or len(requests)>MAX_REQUESTS or any(len(rows)>=5000 for rows in (events,stages,policies,usage))})))
