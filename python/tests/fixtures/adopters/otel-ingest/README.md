# otel-ingest fixture, status: preview (observe only)
Writes the standard OTLP exporter variables to `.env`: endpoint = dashboard URL (the exporter appends `/v1/traces`; the
dashboard answers `/v1/traces` and `/api/otlp/v1/traces`), protocol http/protobuf (the Python OTLP/HTTP exporter sends protobuf only; the http/json written before was
ignored on a real install, 2026-12-18), `Authorization=Bearer <application
token>`. Source: docs/observe-only-ingest.md (this repo) and runtime_api.py's OTLP route (tests: test_otlp_ingest_pg.py).
Spans are recorded after the fact; nothing is governed. The plan names /v1/traces only: there is no /v1/steps OTLP route
in this repo (the task text mentioned /api/otlp/v1/steps; not found). Never applied by default: only `aq adopt apply otel-ingest`.
Only a trace with a GenAI span (`gen_ai.operation.name` chat / execute_tool / invoke_agent ...) becomes a run; the importer drops
other traces by design (a plain span got 200 and no run on the real install). Preview: the full exporter -> dashboard -> run
path has not been re-run since; the token used is the one-app proxy token (`ccwt_`).
