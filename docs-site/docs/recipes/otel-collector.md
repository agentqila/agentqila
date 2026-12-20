# Send telemetry to an OpenTelemetry Collector

The *OpenTelemetry Collector* preset sends governed run telemetry (traces, metrics, logs) to any OTLP receiver. It is the general route to Datadog, New Relic, Honeycomb, Elastic, Splunk and others: the Collector holds the vendor credentials and exporters.

!!! warning "Verification"
    Tested against a local OTLP stand-in. The New Relic and Honeycomb presets (direct OTLP with an API key header) are **not tried live**.

## Steps

1. Run a Collector with an `otlp` receiver (HTTP on 4318 or gRPC on 4317).
2. **Add from gallery > OpenTelemetry Collector**: endpoint and protocol. Add more destinations by adding more connectors; each has its own level, headers and service name.
3. Restart the proxy; the primary destination configured in `cc.config.json` is unchanged and counts as the first destination.

What leaves is governed by the telemetry data sheet (`docs/telemetry-datasheet.md` in the repository): counts, models, costs and outcomes, never prompts or responses.

A minimal Collector receiver block:

```yaml
receivers:
  otlp:
    protocols:
      http:
      grpc:
```
