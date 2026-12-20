"""Shared leak-test assertions: every exported attribute is catalogued for its signal, passes its kind (the Rust
guard's own check), is no local_only field, carries no string from the sensitive corpus, and every id is a 16-hex
pseudonym."""
import re

from context_compiler.telemetry_catalog import field

_HEX16 = re.compile(r"[0-9a-f]{16}")


def check_clean(items, names, corpus, guard) -> int:
    """items: [(signal, attrs)]; names: exported span/event/metric/log names. Returns how many values were checked."""
    lowered = [s.lower() for s in corpus if s]
    checked = 0
    for signal, attrs in items:
        for k, v in attrs.items():
            f = field(signal, k)
            assert f is not None, f"uncatalogued {signal} field {k!r}"
            assert f["export_class"] != "local_only", f"local_only field {k!r} exported"
            assert guard.conforms(signal, k, v), f"{signal} {k}={v!r} does not match kind {f['kind']}"
            if f["kind"] == "pseudonym" or k.endswith(".id"):
                assert _HEX16.fullmatch(str(v)), f"id {k}={v!r} is not a 16-hex pseudonym"
            text = str(v).lower()
            for s in lowered:
                assert s not in text, f"{signal} {k} leaks {s!r}"
            checked += 1
    for n in names:
        for s in lowered:
            assert s not in str(n).lower(), f"name {n!r} leaks {s!r}"
    return checked


def _walk(spans):
    for s in spans:
        yield s
        yield from _walk(s["children"])


def record_items(records):
    """(items, names) of record dicts (what an exporter would hand to the SDK)."""
    items, names = [], []
    for recs in records:
        for sp in _walk(recs["spans"]):
            items.append(("span", sp["attrs"]))
            names.append(sp["name"])
            for name, _, attrs in sp["events"]:
                items.append(("event", attrs))
                names.append(name)
        for m in recs["metrics"]:
            items.append(("metric_attr", m["attrs"]))
            names.append(m["name"])
        for lg in recs["logs"]:
            items.append(("log_attr", lg["attrs"]))
            names.append(lg["event"])
    return items, names


def sdk_items(spans, reader, logs):
    """(items, names) of what the SDK's in-memory exporters received, the resource of every signal included."""
    items, names = [], []
    for s in spans.get_finished_spans():
        items.append(("span", dict(s.attributes)))
        items.append(("resource", dict(s.resource.attributes)))
        names.append(s.name)
        for e in s.events:
            items.append(("event", dict(e.attributes)))
            names.append(e.name)
    data = reader.get_metrics_data()
    for rm in (data.resource_metrics if data else ()):
        items.append(("resource", dict(rm.resource.attributes)))
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                names.append(m.name)
                for p in m.data.data_points:
                    items.append(("metric_attr", dict(p.attributes)))
    for ld in logs.get_finished_logs():
        items.append(("log_attr", dict(ld.log_record.attributes)))
        names.append(str(ld.log_record.body))
        res = getattr(ld, "resource", None) or getattr(ld.log_record, "resource", None)
        if res is not None:
            items.append(("resource", dict(res.attributes)))
    return items, names
