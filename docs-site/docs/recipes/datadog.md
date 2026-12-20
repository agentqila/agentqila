# Send data to Datadog

Two routes. Both follow Datadog's documentation and are **not tried live**.

!!! warning "Verification"
    Not tried against a real Datadog account. The request shapes are tested against local stand-ins only.

## Audit events as logs

**Add from gallery > Datadog logs**: choose your Datadog site and give a reference to your API key (`env:DD_API_KEY`). Events are posted as a JSON array to `https://http-intake.logs.<site>/api/v2/logs` with the `DD-API-KEY` header. Datadog expects `message`, `ddsource` and `service` for best parsing; add a log pipeline that maps `event.action` and `event.actor`, or send through an OpenTelemetry Collector with a transform.

## Run telemetry (OpenTelemetry)

Run a Datadog Agent with OTLP enabled, or an OpenTelemetry Collector with the Datadog exporter, and point **Datadog (OpenTelemetry)** at its OTLP/HTTP receiver (for example `http://localhost:4318`). AgentQila never sends to Datadog directly for traces, so the API key stays in the Agent or Collector.

Spans carry the GenAI attributes (`gen_ai.request.model`, `gen_ai.usage.*`, `execute_tool` spans); see the data sheet (`docs/telemetry-datasheet.md`).
