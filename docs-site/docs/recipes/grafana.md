# Send telemetry to Grafana

Run telemetry goes to Grafana Cloud (Tempo, Mimir, Loki) through its OTLP gateway, or to a self-hosted stack through an OpenTelemetry Collector.

!!! warning "Verification"
    The Grafana Cloud preset is **not tried live**. The generic OTLP path was exercised against a local stand-in.

## Grafana Cloud

1. In your stack's details page, find the OTLP endpoint region and create a token. Build the header value `Basic <base64(instanceId:token)>` and keep it in an environment variable such as `GRAFANA_OTLP_AUTH`.
2. **Add from gallery > Grafana Cloud**: the stack region id and the reference `env:GRAFANA_OTLP_AUTH`.
3. **Test** sends an empty OTLP logs request to `https://otlp-gateway-<region>.grafana.net/otlp/v1/logs`; turn it on and restart the proxy (destinations are read at start).

## Self-hosted

Run an OpenTelemetry Collector with an OTLP receiver and Tempo, Mimir and Loki exporters, and use the *OpenTelemetry Collector* preset against it. The repository's `grafana/` folder has dashboards that read the product's own metrics.
